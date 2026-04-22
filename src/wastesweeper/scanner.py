"""
scanner.py — Core scanning logic for WasteSweeper.

This module provides the `ClusterScanner` class which connects to a Kubernetes
cluster via the current active kubeconfig context and exposes three distinct
scanning methods aligned with common FinOps waste categories:

  * find_unbound_pvcs()      — PersistentVolumeClaims stuck in Pending state
  * find_orphaned_services() — LoadBalancer Services with no healthy backing Pods
  * find_limitless_pods()    — Pods (in Running state) missing CPU or Memory limits

Design decisions:
  - All methods return plain dataclasses so callers (CLI, tests) are decoupled
    from the raw kubernetes API object model.
  - Namespace filtering is optional; omitting it scans the entire cluster.
  - The scanner loads the kubeconfig once at construction time so the config
    can be injected/mocked cleanly in unit tests.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from kubernetes import client, config
from kubernetes.client.exceptions import ApiException

if TYPE_CHECKING:
    from kubernetes.client import CoreV1Api

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Result dataclasses
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class UnboundPVC:
    """A PersistentVolumeClaim that is in a non-Bound phase (typically Pending)."""

    namespace: str
    name: str
    phase: str
    storage_class: str
    capacity: str
    age_days: float


@dataclass(frozen=True)
class OrphanedService:
    """A LoadBalancer Service whose label selector matches zero running Pods."""

    namespace: str
    name: str
    external_ip: str
    ports: str
    selector: dict[str, str]


@dataclass(frozen=True)
class LimitlessPod:
    """A Running Pod that has at least one container missing CPU or Memory limits."""

    namespace: str
    pod_name: str
    container_name: str
    missing_cpu_limit: bool
    missing_memory_limit: bool


@dataclass
class ScanResults:
    """Aggregated results from a full cluster scan."""

    unbound_pvcs: list[UnboundPVC] = field(default_factory=list)
    orphaned_services: list[OrphanedService] = field(default_factory=list)
    limitless_pods: list[LimitlessPod] = field(default_factory=list)

    @property
    def total_issues(self) -> int:
        return (
            len(self.unbound_pvcs)
            + len(self.orphaned_services)
            + len(self.limitless_pods)
        )


# ---------------------------------------------------------------------------
# Helper utilities
# ---------------------------------------------------------------------------

_BYTES_PER_GIB = 1024**3


def _format_quantity(quantity: str | None) -> str:
    """Return quantity string or '—' when absent."""
    return quantity if quantity else "—"


def _age_in_days(creation_timestamp) -> float:
    """Compute age in fractional days from a k8s metadata timestamp."""
    from datetime import datetime, timezone

    if creation_timestamp is None:
        return 0.0
    now = datetime.now(tz=timezone.utc)
    delta = now - creation_timestamp
    return round(delta.total_seconds() / 86_400, 1)


def _selector_matches_running_pods(
    v1: CoreV1Api,
    namespace: str,
    selector: dict[str, str],
) -> bool:
    """Return True if *any* Running pod in the namespace matches the selector."""
    if not selector:
        # Headless / external-name services — not applicable
        return True

    label_selector = ",".join(f"{k}={v}" for k, v in selector.items())
    try:
        pods = v1.list_namespaced_pod(
            namespace=namespace,
            label_selector=label_selector,
            field_selector="status.phase=Running",
        )
        return len(pods.items) > 0
    except ApiException as exc:
        logger.warning("Could not list pods in %s: %s", namespace, exc)
        return True  # conservative: don't flag if we can't confirm


# ---------------------------------------------------------------------------
# Main scanner class
# ---------------------------------------------------------------------------


class ClusterScanner:
    """Connects to the active kubeconfig context and scans for wasted resources."""

    def __init__(self, namespace: str | None = None, in_cluster: bool = False) -> None:
        """
        Args:
            namespace:  If provided, restrict all scans to this namespace.
                        If ``None``, all namespaces are scanned.
            in_cluster: If ``True``, use the pod's service-account credentials
                        instead of a local kubeconfig file (for running inside k8s).
        """
        self.namespace = namespace

        if in_cluster:
            config.load_incluster_config()
        else:
            config.load_kube_config()

        self._v1: CoreV1Api = client.CoreV1Api()

    # ------------------------------------------------------------------
    # Public scanning methods
    # ------------------------------------------------------------------

    def find_unbound_pvcs(self) -> list[UnboundPVC]:
        """
        Find PersistentVolumeClaims that are NOT in the ``Bound`` phase.

        These represent storage that is either provisioning-stuck or completely
        unused, and may still incur costs depending on the storage provider.

        Returns:
            A list of :class:`UnboundPVC` instances.
        """
        results: list[UnboundPVC] = []

        try:
            if self.namespace:
                pvc_list = self._v1.list_namespaced_persistent_volume_claim(
                    namespace=self.namespace
                )
            else:
                pvc_list = self._v1.list_persistent_volume_claim_for_all_namespaces()
        except ApiException as exc:
            logger.error("Failed to list PVCs: %s", exc)
            return results

        for pvc in pvc_list.items:
            phase = pvc.status.phase if pvc.status else "Unknown"
            if phase == "Bound":
                continue

            meta = pvc.metadata
            spec = pvc.spec
            capacity = _format_quantity(
                (pvc.status.capacity or {}).get("storage") if pvc.status else None
            )

            results.append(
                UnboundPVC(
                    namespace=meta.namespace,
                    name=meta.name,
                    phase=phase or "Unknown",
                    storage_class=spec.storage_class_name or "—",
                    capacity=capacity,
                    age_days=_age_in_days(meta.creation_timestamp),
                )
            )

        logger.info("Found %d unbound PVCs.", len(results))
        return results

    def find_orphaned_services(self) -> list[OrphanedService]:
        """
        Find LoadBalancer-type Services whose selector matches no running Pods.

        An orphaned LoadBalancer consumes a cloud-provider IP address allocation
        and (in most providers) incurs hourly charges even when idle.

        Returns:
            A list of :class:`OrphanedService` instances.
        """
        results: list[OrphanedService] = []

        try:
            if self.namespace:
                svc_list = self._v1.list_namespaced_service(namespace=self.namespace)
            else:
                svc_list = self._v1.list_service_for_all_namespaces()
        except ApiException as exc:
            logger.error("Failed to list Services: %s", exc)
            return results

        for svc in svc_list.items:
            if svc.spec.type != "LoadBalancer":
                continue

            selector: dict[str, str] = svc.spec.selector or {}
            namespace: str = svc.metadata.namespace
            name: str = svc.metadata.name

            # Resolve external IP
            ingresses = (svc.status.load_balancer.ingress or []) if svc.status else []
            if ingresses:
                external_ip = ingresses[0].ip or ingresses[0].hostname or "<pending>"
            else:
                external_ip = "<pending>"

            # Format ports
            ports = ", ".join(
                f"{p.port}/{p.protocol}" for p in (svc.spec.ports or [])
            )

            if _selector_matches_running_pods(self._v1, namespace, selector):
                continue  # has healthy backends — skip

            results.append(
                OrphanedService(
                    namespace=namespace,
                    name=name,
                    external_ip=external_ip,
                    ports=ports,
                    selector=selector,
                )
            )

        logger.info("Found %d orphaned LoadBalancer services.", len(results))
        return results

    def find_limitless_pods(self) -> list[LimitlessPod]:
        """
        Find Running Pods that have containers with no CPU or Memory resource limits.

        Containers without limits can consume unbounded node resources, causing
        noisy-neighbour effects and unexpected cloud bills from over-provisioned nodes.

        Returns:
            A list of :class:`LimitlessPod` instances (one entry per offending container).
        """
        results: list[LimitlessPod] = []

        try:
            if self.namespace:
                pod_list = self._v1.list_namespaced_pod(
                    namespace=self.namespace,
                    field_selector="status.phase=Running",
                )
            else:
                pod_list = self._v1.list_pod_for_all_namespaces(
                    field_selector="status.phase=Running"
                )
        except ApiException as exc:
            logger.error("Failed to list Pods: %s", exc)
            return results

        for pod in pod_list.items:
            pod_name: str = pod.metadata.name
            namespace: str = pod.metadata.namespace

            for container in pod.spec.containers:
                limits = container.resources.limits if container.resources else None
                missing_cpu = not (limits and limits.get("cpu"))
                missing_mem = not (limits and limits.get("memory"))

                if missing_cpu or missing_mem:
                    results.append(
                        LimitlessPod(
                            namespace=namespace,
                            pod_name=pod_name,
                            container_name=container.name,
                            missing_cpu_limit=missing_cpu,
                            missing_memory_limit=missing_mem,
                        )
                    )

        logger.info("Found %d limitless pod/container combos.", len(results))
        return results

    def full_scan(self) -> ScanResults:
        """
        Run all three scanners and return an aggregated :class:`ScanResults`.

        This is a convenience wrapper for the CLI ``sweeper scan`` command.
        """
        return ScanResults(
            unbound_pvcs=self.find_unbound_pvcs(),
            orphaned_services=self.find_orphaned_services(),
            limitless_pods=self.find_limitless_pods(),
        )

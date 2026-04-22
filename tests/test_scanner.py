"""
test_scanner.py — Offline unit tests for the ClusterScanner.

Strategy
--------
We mock `kubernetes.config.load_kube_config` so no real cluster is needed,
then inject hand-crafted mock objects that mimic the Kubernetes Python client's
object model. Every test function is entirely self-contained.

Run with:
    pytest
    pytest -v --cov=wastesweeper --cov-report=term-missing
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from wastesweeper.scanner import (
    ClusterScanner,
    LimitlessPod,
    OrphanedService,
    ScanResults,
    UnboundPVC,
)

# ---------------------------------------------------------------------------
# Helpers — build fake k8s objects
# ---------------------------------------------------------------------------


def _ts(days_ago: float = 0) -> datetime:
    """Return a timezone-aware datetime `days_ago` days in the past."""
    return datetime.now(tz=timezone.utc) - timedelta(days=days_ago)


def _pvc(
    name: str,
    namespace: str = "default",
    phase: str = "Pending",
    storage_class: str = "standard",
    capacity: str | None = None,
    age_days: float = 5,
) -> MagicMock:
    """Construct a minimal fake PVC API object."""
    pvc = MagicMock()
    pvc.metadata.name = name
    pvc.metadata.namespace = namespace
    pvc.metadata.creation_timestamp = _ts(age_days)
    pvc.spec.storage_class_name = storage_class
    pvc.status.phase = phase
    pvc.status.capacity = {"storage": capacity} if capacity else {}
    return pvc


def _service(
    name: str,
    namespace: str = "default",
    svc_type: str = "LoadBalancer",
    selector: dict[str, str] | None = None,
    external_ip: str = "203.0.113.10",
    ports: list[tuple[int, str]] | None = None,
) -> MagicMock:
    """Construct a minimal fake Service API object."""
    svc = MagicMock()
    svc.metadata.name = name
    svc.metadata.namespace = namespace
    svc.spec.type = svc_type
    # Use None sentinel: if caller passes selector={} we must preserve the empty dict.
    # Assign via __setattr__ on the spec MagicMock so it is not auto-created.
    resolved_selector = {"app": name} if selector is None else selector
    svc.spec.selector = resolved_selector
    svc.spec.ports = [
        MagicMock(port=p, protocol=proto) for p, proto in (ports or [(80, "TCP")])
    ]
    ingress = MagicMock()
    ingress.ip = external_ip
    ingress.hostname = None
    svc.status.load_balancer.ingress = [ingress]
    return svc


def _pod(
    name: str,
    namespace: str = "default",
    phase: str = "Running",
    containers: list[dict[str, Any]] | None = None,
    labels: dict[str, str] | None = None,
) -> MagicMock:
    """
    Construct a minimal fake Pod API object.

    `containers` is a list of dicts:
        {"name": "app", "cpu_limit": "500m", "memory_limit": "256Mi"}
    Omit a key to simulate a missing limit.
    """
    pod = MagicMock()
    pod.metadata.name = name
    pod.metadata.namespace = namespace
    pod.metadata.labels = labels or {"app": name}
    pod.status.phase = phase

    mock_containers = []
    for c in containers or [{"name": "app"}]:
        container = MagicMock()
        container.name = c.get("name", "app")
        limits: dict[str, str] = {}
        if "cpu_limit" in c:
            limits["cpu"] = c["cpu_limit"]
        if "memory_limit" in c:
            limits["memory"] = c["memory_limit"]
        container.resources.limits = limits if limits else None
        mock_containers.append(container)

    pod.spec.containers = mock_containers
    return pod


# ---------------------------------------------------------------------------
# Fixture: a pre-wired ClusterScanner with a mocked CoreV1Api
# ---------------------------------------------------------------------------


@pytest.fixture()
def scanner() -> tuple[ClusterScanner, MagicMock]:
    """
    Yield (scanner_instance, mock_v1_api).

    The kubeconfig loading and CoreV1Api construction are both patched so
    the scanner can be instantiated without any real cluster.
    """
    with (
        patch("wastesweeper.scanner.config.load_kube_config"),
        patch("wastesweeper.scanner.client.CoreV1Api") as mock_v1_cls,
    ):
        mock_v1 = MagicMock()
        mock_v1_cls.return_value = mock_v1
        sc = ClusterScanner(namespace=None)
        yield sc, mock_v1


# ===========================================================================
# Tests: find_unbound_pvcs
# ===========================================================================


class TestFindUnboundPvcs:
    def test_returns_empty_when_all_bound(self, scanner):
        sc, mock_v1 = scanner
        mock_v1.list_persistent_volume_claim_for_all_namespaces.return_value.items = [
            _pvc("pvc-ok", phase="Bound", capacity="10Gi"),
        ]

        result = sc.find_unbound_pvcs()

        assert result == []

    def test_detects_pending_pvc(self, scanner):
        sc, mock_v1 = scanner
        mock_v1.list_persistent_volume_claim_for_all_namespaces.return_value.items = [
            _pvc("pvc-stuck", namespace="staging", phase="Pending", age_days=3),
        ]

        result = sc.find_unbound_pvcs()

        assert len(result) == 1
        found = result[0]
        assert isinstance(found, UnboundPVC)
        assert found.name == "pvc-stuck"
        assert found.namespace == "staging"
        assert found.phase == "Pending"
        assert found.age_days == pytest.approx(3.0, abs=0.1)

    def test_detects_lost_pvc(self, scanner):
        sc, mock_v1 = scanner
        mock_v1.list_persistent_volume_claim_for_all_namespaces.return_value.items = [
            _pvc("pvc-lost", phase="Lost", capacity="50Gi", storage_class="ssd"),
        ]

        result = sc.find_unbound_pvcs()

        assert len(result) == 1
        assert result[0].phase == "Lost"
        assert result[0].storage_class == "ssd"

    def test_mixed_pvcs_only_returns_unbound(self, scanner):
        sc, mock_v1 = scanner
        mock_v1.list_persistent_volume_claim_for_all_namespaces.return_value.items = [
            _pvc("pvc-bound", phase="Bound"),
            _pvc("pvc-pending-1", phase="Pending"),
            _pvc("pvc-pending-2", phase="Pending"),
        ]

        result = sc.find_unbound_pvcs()

        assert len(result) == 2
        names = {r.name for r in result}
        assert names == {"pvc-pending-1", "pvc-pending-2"}

    def test_capacity_is_populated_when_present(self, scanner):
        sc, mock_v1 = scanner
        mock_v1.list_persistent_volume_claim_for_all_namespaces.return_value.items = [
            _pvc("pvc-with-cap", phase="Pending", capacity="20Gi"),
        ]

        result = sc.find_unbound_pvcs()
        assert result[0].capacity == "20Gi"

    def test_namespace_scoped_scan_uses_namespaced_api(self):
        """When namespace is set, the scanner must call the namespaced endpoint."""
        with (
            patch("wastesweeper.scanner.config.load_kube_config"),
            patch("wastesweeper.scanner.client.CoreV1Api") as mock_v1_cls,
        ):
            mock_v1 = MagicMock()
            mock_v1_cls.return_value = mock_v1
            mock_v1.list_namespaced_persistent_volume_claim.return_value.items = []

            sc = ClusterScanner(namespace="production")
            sc.find_unbound_pvcs()

            mock_v1.list_namespaced_persistent_volume_claim.assert_called_once_with(
                namespace="production"
            )
            mock_v1.list_persistent_volume_claim_for_all_namespaces.assert_not_called()


# ===========================================================================
# Tests: find_orphaned_services
# ===========================================================================


class TestFindOrphanedServices:
    def test_returns_empty_when_no_loadbalancers(self, scanner):
        sc, mock_v1 = scanner
        svc = _service("cluster-ip-svc", svc_type="ClusterIP")
        mock_v1.list_service_for_all_namespaces.return_value.items = [svc]

        result = sc.find_orphaned_services()

        assert result == []

    def test_detects_loadbalancer_with_no_pods(self, scanner):
        sc, mock_v1 = scanner
        # Service exists but no running pods match its selector
        svc = _service("orphan-lb", namespace="prod", selector={"app": "ghost-app"})
        mock_v1.list_service_for_all_namespaces.return_value.items = [svc]
        # Pod list returns empty → no healthy backends
        mock_v1.list_namespaced_pod.return_value.items = []

        result = sc.find_orphaned_services()

        assert len(result) == 1
        found = result[0]
        assert isinstance(found, OrphanedService)
        assert found.name == "orphan-lb"
        assert found.namespace == "prod"
        assert found.external_ip == "203.0.113.10"

    def test_healthy_service_not_flagged(self, scanner):
        sc, mock_v1 = scanner
        svc = _service("healthy-lb", selector={"app": "web"})
        mock_v1.list_service_for_all_namespaces.return_value.items = [svc]
        # A running pod exists
        mock_v1.list_namespaced_pod.return_value.items = [_pod("web-abc", labels={"app": "web"})]

        result = sc.find_orphaned_services()

        assert result == []

    def test_pending_external_ip_is_captured(self, scanner):
        sc, mock_v1 = scanner
        svc = _service("pending-lb", external_ip="")
        svc.status.load_balancer.ingress = []  # no ingress yet → <pending>
        mock_v1.list_service_for_all_namespaces.return_value.items = [svc]
        mock_v1.list_namespaced_pod.return_value.items = []

        result = sc.find_orphaned_services()

        assert result[0].external_ip == "<pending>"

    def test_ports_are_formatted_correctly(self, scanner):
        sc, mock_v1 = scanner
        svc = _service("multi-port-lb", ports=[(80, "TCP"), (443, "TCP")])
        mock_v1.list_service_for_all_namespaces.return_value.items = [svc]
        mock_v1.list_namespaced_pod.return_value.items = []

        result = sc.find_orphaned_services()

        assert "80/TCP" in result[0].ports
        assert "443/TCP" in result[0].ports

    def test_service_without_selector_is_not_flagged(self, scanner):
        """Services with no selector (e.g. ExternalName proxies) should be skipped."""
        sc, mock_v1 = scanner
        svc = _service("external-name-svc", selector={})
        mock_v1.list_service_for_all_namespaces.return_value.items = [svc]

        result = sc.find_orphaned_services()

        assert result == []


# ===========================================================================
# Tests: find_limitless_pods
# ===========================================================================


class TestFindLimitlessPods:
    def test_returns_empty_when_all_pods_have_limits(self, scanner):
        sc, mock_v1 = scanner
        pod = _pod(
            "well-configured",
            containers=[{"name": "app", "cpu_limit": "500m", "memory_limit": "256Mi"}],
        )
        mock_v1.list_pod_for_all_namespaces.return_value.items = [pod]

        result = sc.find_limitless_pods()

        assert result == []

    def test_detects_pod_missing_both_limits(self, scanner):
        sc, mock_v1 = scanner
        pod = _pod("bad-pod", containers=[{"name": "app"}])  # no limits
        mock_v1.list_pod_for_all_namespaces.return_value.items = [pod]

        result = sc.find_limitless_pods()

        assert len(result) == 1
        found = result[0]
        assert isinstance(found, LimitlessPod)
        assert found.pod_name == "bad-pod"
        assert found.container_name == "app"
        assert found.missing_cpu_limit is True
        assert found.missing_memory_limit is True

    def test_detects_pod_missing_only_cpu_limit(self, scanner):
        sc, mock_v1 = scanner
        pod = _pod("no-cpu-limit", containers=[{"name": "app", "memory_limit": "512Mi"}])
        mock_v1.list_pod_for_all_namespaces.return_value.items = [pod]

        result = sc.find_limitless_pods()

        assert len(result) == 1
        assert result[0].missing_cpu_limit is True
        assert result[0].missing_memory_limit is False

    def test_detects_pod_missing_only_memory_limit(self, scanner):
        sc, mock_v1 = scanner
        pod = _pod("no-mem-limit", containers=[{"name": "app", "cpu_limit": "200m"}])
        mock_v1.list_pod_for_all_namespaces.return_value.items = [pod]

        result = sc.find_limitless_pods()

        assert len(result) == 1
        assert result[0].missing_cpu_limit is False
        assert result[0].missing_memory_limit is True

    def test_multi_container_pod_each_container_checked(self, scanner):
        sc, mock_v1 = scanner
        pod = _pod(
            "multi-container",
            containers=[
                {"name": "sidecar", "cpu_limit": "100m", "memory_limit": "64Mi"},  # OK
                {"name": "app"},  # missing both
            ],
        )
        mock_v1.list_pod_for_all_namespaces.return_value.items = [pod]

        result = sc.find_limitless_pods()

        assert len(result) == 1
        assert result[0].container_name == "app"

    def test_multiple_offending_pods(self, scanner):
        sc, mock_v1 = scanner
        pods = [
            _pod("pod-a", containers=[{"name": "x"}]),
            _pod("pod-b", containers=[{"name": "y"}]),
        ]
        mock_v1.list_pod_for_all_namespaces.return_value.items = pods

        result = sc.find_limitless_pods()

        assert len(result) == 2
        pod_names = {r.pod_name for r in result}
        assert pod_names == {"pod-a", "pod-b"}


# ===========================================================================
# Tests: ScanResults
# ===========================================================================


class TestScanResults:
    def test_total_issues_sums_all_categories(self):
        results = ScanResults(
            unbound_pvcs=[MagicMock() for _ in range(2)],
            orphaned_services=[MagicMock()],
            limitless_pods=[MagicMock() for _ in range(3)],
        )
        assert results.total_issues == 6

    def test_total_issues_is_zero_for_clean_cluster(self):
        assert ScanResults().total_issues == 0


# ===========================================================================
# Tests: full_scan integration
# ===========================================================================


class TestFullScan:
    def test_full_scan_aggregates_results(self):
        with (
            patch("wastesweeper.scanner.config.load_kube_config"),
            patch("wastesweeper.scanner.client.CoreV1Api") as mock_v1_cls,
        ):
            mock_v1 = MagicMock()
            mock_v1_cls.return_value = mock_v1

            mock_v1.list_persistent_volume_claim_for_all_namespaces.return_value.items = [
                _pvc("lost-pvc", phase="Lost"),
            ]
            # LB service with no pods
            mock_v1.list_service_for_all_namespaces.return_value.items = [
                _service("dangling-lb"),
            ]
            mock_v1.list_namespaced_pod.return_value.items = []  # no pods for LB
            # Running pod with no limits
            mock_v1.list_pod_for_all_namespaces.return_value.items = [
                _pod("limitless", containers=[{"name": "app"}]),
            ]

            sc = ClusterScanner()
            results = sc.full_scan()

        assert isinstance(results, ScanResults)
        assert len(results.unbound_pvcs) == 1
        assert len(results.orphaned_services) == 1
        assert len(results.limitless_pods) == 1
        assert results.total_issues == 3

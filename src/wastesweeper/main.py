"""
main.py — WasteSweeper CLI entrypoint.

Entry-point defined in pyproject.toml:
    [project.scripts]
    sweeper = "wastesweeper.main:app"

Usage:
    sweeper scan
    sweeper scan --namespace kube-system
    sweeper scan --namespace default --in-cluster
    sweeper scan --pvcs-only
    sweeper --version
"""

from __future__ import annotations

import logging
import sys
from enum import Enum
from typing import Annotated, Optional

import typer
from rich.console import Console
from rich.text import Text
from rich import print as rprint

from wastesweeper import __version__
from wastesweeper.display import (
    console,
    render_limitless_pods,
    render_orphaned_services,
    render_summary,
    render_unbound_pvcs,
)
from wastesweeper.scanner import ClusterScanner

# ---------------------------------------------------------------------------
# App setup
# ---------------------------------------------------------------------------

app = typer.Typer(
    name="sweeper",
    help=(
        "[bold cyan]WasteSweeper[/bold cyan] 🧹  "
        "Scan your Kubernetes cluster for wasted cloud resources."
    ),
    rich_markup_mode="rich",
    no_args_is_help=True,
    add_completion=True,
)


# ---------------------------------------------------------------------------
# Version callback
# ---------------------------------------------------------------------------


def _version_callback(value: bool) -> None:
    if value:
        rprint(f"[bold cyan]WasteSweeper[/bold cyan] version [green]{__version__}[/green]")
        raise typer.Exit()


# ---------------------------------------------------------------------------
# scan command
# ---------------------------------------------------------------------------


@app.command(name="scan", help="Scan the cluster and report wasted resources.")
def scan(
    namespace: Annotated[
        Optional[str],
        typer.Option(
            "--namespace",
            "-n",
            help="Restrict the scan to a single namespace. Defaults to all namespaces.",
            show_default=False,
        ),
    ] = None,
    in_cluster: Annotated[
        bool,
        typer.Option(
            "--in-cluster",
            help="Use in-cluster service account credentials instead of kubeconfig.",
        ),
    ] = False,
    pvcs_only: Annotated[
        bool,
        typer.Option("--pvcs-only", help="Only scan for unbound PVCs."),
    ] = False,
    services_only: Annotated[
        bool,
        typer.Option("--services-only", help="Only scan for orphaned LoadBalancer services."),
    ] = False,
    pods_only: Annotated[
        bool,
        typer.Option("--pods-only", help="Only scan for pods missing resource limits."),
    ] = False,
    verbose: Annotated[
        bool,
        typer.Option("--verbose", "-v", help="Enable debug logging."),
    ] = False,
    version: Annotated[
        Optional[bool],
        typer.Option(
            "--version",
            callback=_version_callback,
            is_eager=True,
            help="Show version and exit.",
        ),
    ] = None,
) -> None:
    """
    Connect to the current kubeconfig context and scan for wasted Kubernetes resources.

    Reports on:

    \b
    • 💾 Unbound PersistentVolumeClaims  (Pending/Lost phase)
    • 🌐 Orphaned LoadBalancer Services  (no matching running pods)
    • ⚠️  Pods missing CPU/Memory limits  (potential runaway costs)
    """
    if verbose:
        logging.basicConfig(
            level=logging.DEBUG,
            format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        )
    else:
        logging.basicConfig(level=logging.WARNING)

    # Resolve which checks to run
    run_all = not (pvcs_only or services_only or pods_only)

    # Banner
    console.print()
    console.rule(
        Text("🧹  WasteSweeper — Kubernetes FinOps Scanner", style="bold cyan"),
        style="cyan dim",
    )
    scope = f"[bold]{namespace}[/bold]" if namespace else "[bold]all namespaces[/bold]"
    console.print(f"  Scanning {scope} …\n", style="dim")

    # Connect
    try:
        scanner = ClusterScanner(namespace=namespace, in_cluster=in_cluster)
    except Exception as exc:
        console.print(f"[bold red]✗  Failed to connect to cluster:[/bold red] {exc}")
        console.print(
            "  Make sure your kubeconfig is configured correctly "
            "(e.g. [cyan]kubectl cluster-info[/cyan]).",
            style="dim",
        )
        raise typer.Exit(code=1) from exc

    # Execute scans
    unbound_pvcs = scanner.find_unbound_pvcs() if (run_all or pvcs_only) else []
    orphaned_svcs = scanner.find_orphaned_services() if (run_all or services_only) else []
    limitless_pods = scanner.find_limitless_pods() if (run_all or pods_only) else []

    # Render results
    if run_all or pvcs_only:
        render_unbound_pvcs(unbound_pvcs)
    if run_all or services_only:
        render_orphaned_services(orphaned_svcs)
    if run_all or pods_only:
        render_limitless_pods(limitless_pods)

    # Summary
    from wastesweeper.scanner import ScanResults

    results = ScanResults(
        unbound_pvcs=unbound_pvcs,
        orphaned_services=orphaned_svcs,
        limitless_pods=limitless_pods,
    )
    render_summary(results)
    console.print()

    # Non-zero exit code if issues found — useful in CI pipelines
    if results.total_issues > 0:
        raise typer.Exit(code=1)


# ---------------------------------------------------------------------------
# Main guard
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    app()

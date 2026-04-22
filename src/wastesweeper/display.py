"""
display.py — Rich terminal rendering helpers for WasteSweeper.

Separating rendering from CLI logic keeps main.py thin and makes it
trivial to add alternative output formats (JSON, CSV) later.
"""

from __future__ import annotations

from rich import box
from rich.console import Console
from rich.panel import Panel
from rich.table import Table
from rich.text import Text
from rich import print as rprint

from wastesweeper.scanner import ScanResults, UnboundPVC, OrphanedService, LimitlessPod

console = Console()


# ---------------------------------------------------------------------------
# Section header
# ---------------------------------------------------------------------------


def _section(title: str, icon: str, count: int, color: str) -> Panel:
    badge_color = "red bold" if count > 0 else "green bold"
    badge = Text(f"  {count} issue{'s' if count != 1 else ''}  ", style=badge_color)
    header = Text(f"{icon}  {title}", style=f"bold {color}")
    return Panel(
        Text.assemble(header, "  ", badge),
        border_style=color,
        expand=False,
    )


# ---------------------------------------------------------------------------
# Individual tables
# ---------------------------------------------------------------------------


def render_unbound_pvcs(pvcs: list[UnboundPVC]) -> None:
    console.print(_section("Unbound PersistentVolumeClaims", "💾", len(pvcs), "yellow"))

    if not pvcs:
        console.print("  [green]✓ No unbound PVCs found.[/green]\n")
        return

    table = Table(
        box=box.ROUNDED,
        show_header=True,
        header_style="bold magenta",
        border_style="dim",
        show_lines=True,
    )
    table.add_column("Namespace", style="cyan", no_wrap=True)
    table.add_column("PVC Name", style="white bold")
    table.add_column("Phase", style="yellow")
    table.add_column("Storage Class", style="blue")
    table.add_column("Capacity", justify="right", style="bright_white")
    table.add_column("Age (days)", justify="right", style="dim")

    for pvc in pvcs:
        phase_color = "red" if pvc.phase == "Pending" else "yellow"
        table.add_row(
            pvc.namespace,
            pvc.name,
            f"[{phase_color}]{pvc.phase}[/{phase_color}]",
            pvc.storage_class,
            pvc.capacity,
            str(pvc.age_days),
        )

    console.print(table)
    console.print()


def render_orphaned_services(services: list[OrphanedService]) -> None:
    console.print(_section("Orphaned LoadBalancer Services", "🌐", len(services), "red"))

    if not services:
        console.print("  [green]✓ No orphaned LoadBalancer services found.[/green]\n")
        return

    table = Table(
        box=box.ROUNDED,
        show_header=True,
        header_style="bold magenta",
        border_style="dim",
        show_lines=True,
    )
    table.add_column("Namespace", style="cyan", no_wrap=True)
    table.add_column("Service Name", style="white bold")
    table.add_column("External IP", style="bright_yellow")
    table.add_column("Ports", style="blue")
    table.add_column("Selector", style="dim")

    for svc in services:
        selector_str = ", ".join(f"{k}={v}" for k, v in svc.selector.items()) or "—"
        table.add_row(
            svc.namespace,
            svc.name,
            svc.external_ip,
            svc.ports,
            selector_str,
        )

    console.print(table)
    console.print()


def render_limitless_pods(pods: list[LimitlessPod]) -> None:
    console.print(_section("Pods Missing Resource Limits", "⚠️ ", len(pods), "orange3"))

    if not pods:
        console.print("  [green]✓ All running pods have resource limits set.[/green]\n")
        return

    table = Table(
        box=box.ROUNDED,
        show_header=True,
        header_style="bold magenta",
        border_style="dim",
        show_lines=True,
    )
    table.add_column("Namespace", style="cyan", no_wrap=True)
    table.add_column("Pod Name", style="white bold")
    table.add_column("Container", style="white")
    table.add_column("Missing CPU Limit", justify="center")
    table.add_column("Missing Memory Limit", justify="center")

    for pod in pods:
        cpu_badge = "[red]✗ YES[/red]" if pod.missing_cpu_limit else "[green]✓ NO[/green]"
        mem_badge = "[red]✗ YES[/red]" if pod.missing_memory_limit else "[green]✓ NO[/green]"
        table.add_row(
            pod.namespace,
            pod.pod_name,
            pod.container_name,
            cpu_badge,
            mem_badge,
        )

    console.print(table)
    console.print()


# ---------------------------------------------------------------------------
# Summary footer
# ---------------------------------------------------------------------------


def render_summary(results: ScanResults) -> None:
    total = results.total_issues
    color = "red" if total > 0 else "green"
    icon = "🔥" if total > 0 else "🎉"

    summary_table = Table(box=box.SIMPLE_HEAD, show_header=False, border_style="dim")
    summary_table.add_column(style="bold")
    summary_table.add_column(justify="right")

    summary_table.add_row("💾 Unbound PVCs", str(len(results.unbound_pvcs)))
    summary_table.add_row("🌐 Orphaned LoadBalancers", str(len(results.orphaned_services)))
    summary_table.add_row("⚠️  Limitless Pods", str(len(results.limitless_pods)))
    summary_table.add_row("─" * 28, "─────")
    summary_table.add_row(
        f"[{color} bold]Total Issues[/{color} bold]",
        f"[{color} bold]{total}[/{color} bold]",
    )

    console.print(
        Panel(
            summary_table,
            title=f"[bold]{icon}  Scan Summary[/bold]",
            border_style=color,
            expand=False,
        )
    )

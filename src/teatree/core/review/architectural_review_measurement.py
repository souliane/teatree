"""Measure the architecture review's checkout before the judgement pass."""

from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from teatree.core.models.ticket_checkouts import CheckoutHeadReader

if TYPE_CHECKING:
    from teatree.core.models.task import Task
    from teatree.core.models.types import ArchitectureReviewMeasurement
    from teatree.hooks.portable.check_module_health import ModuleHealth
    from teatree.utils.work_tree import WorkTree

_UNAVAILABLE = "Architecture measurements unavailable for this checkout."


def _clean_at(tree: "WorkTree", head: str) -> bool:
    return (
        not tree.run(
            "--no-optional-locks", "status", "--porcelain", "--untracked-files=normal", "--ignore-submodules=none"
        )
        and tree.run("rev-parse", "HEAD").strip() == head
    )


def _capture(cwd: str | Path) -> tuple["ArchitectureReviewMeasurement", "ModuleHealth"] | None:
    from teatree.hooks.portable.check_module_health import measure_module_health
    from teatree.quality.architecture_graph import (
        BOUNDARY_CONFIGS,
        TACH_CONFIG,
        boundary_check_outcomes,
        internal_import_cycle_groups,
    )
    from teatree.quality.deferred_imports import DEFERRED_IMPORT_LEDGER, measure_deferred_imports
    from teatree.utils.work_tree import WorkTreeError, resolve

    head = CheckoutHeadReader.read_review_path(str(cwd), refusal=_UNAVAILABLE)
    if not head:
        return None
    try:
        tree = resolve(Path(cwd))
        if not _clean_at(tree, head):
            return None
        tracked = set(tree.run("ls-files", "-z", "--", "*.py", DEFERRED_IMPORT_LEDGER, *BOUNDARY_CONFIGS).split("\0"))
        health = measure_module_health(tree.project, paths=tracked)
        counts = measure_deferred_imports(tree.project, tracked)
        cycles = internal_import_cycle_groups(tree.project, health.measured_files | (tracked & {TACH_CONFIG}))
        if cycles is not None:
            counts["internal_import_cycle_groups"] = cycles
        if health.direct_db_uses is not None:
            counts["direct_db_uses"] = health.direct_db_uses
        boundaries = boundary_check_outcomes(tree.project, tracked - {DEFERRED_IMPORT_LEDGER})
        if health.total.modules and _clean_at(tree, head):
            return {
                "head": head,
                "counts": {**asdict(health.total), "over_cap": len(health.over_cap), **counts},
                "boundaries": boundaries,
            }, health
    except (OSError, SyntaxError, ValueError, WorkTreeError):
        return None
    return None


def _package_summary(health: "ModuleHealth") -> str:
    from teatree.hooks.portable.check_module_health import PackageTotals

    packages: dict[str, PackageTotals] = {}
    for package, counts in health.packages.items():
        parents = package.split("/")
        depth = 3 if package.startswith("src/teatree/") else 2
        packages.setdefault("/".join(parents[:depth]), PackageTotals()).add(counts)
    return "\n".join(f"{package}: {counts}" for package, counts in sorted(packages.items()))


def measure_review_checkout(task: "Task", cwd: str | Path | None) -> str:
    captured = _capture(cwd) if cwd else None
    unavailable: ArchitectureReviewMeasurement = {"head": "", "counts": {}}
    row, health = captured if captured is not None else (unavailable, None)
    row["captured_at"] = datetime.now(UTC).isoformat(timespec="microseconds")
    task.ticket.merge_extra(merge_into_dicts={"architecture_review_measurements": {str(task.pk): row}})
    if health is None:
        return _UNAVAILABLE
    return f"{review_measurement_receipt(task)}\nPackage structure\n{_package_summary(health)}"


def review_measurement_receipt(task: "Task") -> str:
    task.ticket.refresh_from_db(fields=["extra"])
    rows = (task.ticket.extra or {}).get("architecture_review_measurements", {})
    key = str(task.pk)
    current = rows.get(key)
    if not current or not current["counts"]:
        return _UNAVAILABLE
    captured_at = current.get("captured_at", "")
    previous = max(
        (row for row in rows.values() if row["counts"] and "" < row.get("captured_at", "") < captured_at),
        key=lambda row: row.get("captured_at", ""),
        default=None,
    )
    values = ", ".join(f"{key}={value}" for key, value in current["counts"].items())
    boundary_results = current.get("boundaries", {})
    boundaries = ", ".join(f"{tool} {status}" for tool, status in boundary_results.items())
    boundary_summary = f"Boundary checks: {boundaries}. " if boundaries else ""
    if not captured_at:
        trend = "Capture time unavailable."
    elif previous is None:
        trend = "First measurement."
    else:
        changes = (
            f"{key} {current['counts'][key] - old:+d}"
            for key, old in previous["counts"].items()
            if key in current["counts"]
        )
        trend = f"Change since {previous['head'][:12]}: {', '.join(changes)}."
    unavailable = {
        "deferred_imports": " Deferred-import measurements unavailable.",
        "internal_import_cycle_groups": " Import graph unavailable.",
        "direct_db_uses": " Direct database-use measurements unavailable.",
    }
    missing = "".join(message for key, message in unavailable.items() if key not in current["counts"])
    return f"Architecture measurements at {current['head'][:12]}: {values}. {boundary_summary}{trend}{missing}"

"""Validate stored overlay ownership and rows left unresolved by migrations."""

from collections.abc import Sequence
from itertools import starmap
from typing import Protocol, cast

import typer
from django.apps import apps
from django.apps.registry import Apps
from django.db import DatabaseError, connections, models, router
from django.db.backends.base.introspection import FieldInfo

from teatree.core.overlay_loader import OverlayConfigResolver

CONFIG_SETTING_SCOPE = "teatree_config_setting.scope"


def _session_phase_unresolved(visited: object, visits: object) -> bool:
    visited = visited or []
    visits = visits or {}
    return (
        not isinstance(visited, list)
        or any(not isinstance(phase, str) for phase in visited)
        or not isinstance(visits, dict)
        or any(not isinstance(phase, str) for phase in visits)
    )


def _pr_branch_unresolved(extra: object, merged_urls: frozenset[str] = frozenset()) -> bool:
    if not isinstance(extra, dict):
        return bool(extra)
    urls = extra.get("pr_urls") or []
    if not isinstance(urls, list):
        return True
    if not urls:
        return False
    index = extra.get("pr_url_by_branch") or {}
    return (
        not isinstance(index, dict)
        or any(not isinstance(url, str) for url in urls)
        or any(url not in index.values() and url not in merged_urls for url in urls)
    )


def _emit(count: int, condition: str, remedy: str) -> bool:
    if count:
        typer.echo(f"FAIL  {count} {condition}. {remedy}")
    return count == 0


def check_blank_work_overlays() -> bool:
    """Recompute every unresolved condition retained by the two migrations."""
    config = apps.get_model("core", "ConfigSetting").objects
    tickets = apps.get_model("core", "Ticket").objects
    sessions = apps.get_model("core", "Session").objects
    worktrees = apps.get_model("core", "Worktree").objects
    merged_urls = frozenset(
        apps.get_model("core", "PullRequest").objects.filter(state="merged").values_list("url", flat=True)
    )
    results = []
    for name, rows in (("Ticket", tickets), ("Session", sessions), ("Worktree", worktrees)):
        results.append(
            _emit(
                rows.filter(overlay="").count(),
                f"blank-overlay {name} row(s)",
                "Identify the owning overlay from the ticket and repositories; set the overlay on all affected rows.",
            )
        )
    results.extend(
        (
            _emit(
                sum(
                    starmap(
                        _session_phase_unresolved, sessions.values_list("visited_phases", "phase_visits").iterator()
                    )
                ),
                "unresolved session phase row(s)",
                "Replace malformed visited_phases with a list of names and phase_visits with a name-to-record object.",
            ),
            _emit(
                sum(
                    _pr_branch_unresolved(extra, merged_urls)
                    for extra in tickets.values_list("extra", flat=True).iterator()
                ),
                "unresolved PR branch row(s)",
                "Repair pr_urls and pr_url_by_branch so every PR URL has a source branch.",
            ),
            _emit(
                sum(
                    bool(extra and not isinstance(extra, dict))
                    or bool(isinstance(extra, dict) and extra.get("dream_gap_key"))
                    for extra in tickets.values_list("extra", flat=True).iterator()
                ),
                "unresolved dream ticket row(s)",
                "Repair the legacy gap key, owner, and batch lists; convert it into dream_gap_batch "
                "and remove legacy keys.",
            ),
        )
    )
    scope_collisions = sum(
        config.filter(scope="t3-teatree", key=key).exists()
        for key in config.filter(scope="teatree").values_list("key", flat=True).iterator()
    )
    results.append(
        _emit(
            scope_collisions,
            "unresolved setting scope collision row(s)",
            "Merge each short-scope value into its t3-teatree target, then delete the short-scope row.",
        )
    )
    return all(results)


class _SchemaIntrospection(Protocol):
    def get_table_description(self, cursor: object, table_name: str) -> Sequence[FieldInfo]: ...


def _stored_names(table: str, column: str, alias: str) -> list[tuple[str | None, int]]:
    metadata = type("Meta", (), {"app_label": "overlay_doctor", "apps": Apps(), "managed": False, "db_table": table})
    projection = type(
        "OverlayRows",
        (models.Model,),
        {"__module__": __name__, "Meta": metadata, "overlay_key": models.TextField(db_column=column)},
    )
    return list(
        projection.objects.using(alias)
        .values("overlay_key")
        .annotate(row_count=models.Count("*"))
        .values_list("overlay_key", "row_count")
    )


def _findings() -> list[str]:
    registered = frozenset(OverlayConfigResolver.all_names())
    db = connections[router.db_for_read(apps.get_model("core", "Ticket"))]
    findings: list[str] = []
    schema = cast("_SchemaIntrospection", db.introspection)
    with db.cursor() as cursor:
        for table in db.introspection.table_names(cursor):
            for column in schema.get_table_description(cursor, table):
                label = f"{table}.{column.name}"
                if "overlay" not in column.name and label != CONFIG_SETTING_SCOPE:
                    continue
                if db.introspection.get_field_type(column.type_code, column) not in {"CharField", "TextField"}:
                    continue
                findings.extend(
                    f"{count} row(s) in {label} name unregistered overlay {name!r}"
                    for name, count in _stored_names(table, column.name, db.alias)
                    if name and name not in registered
                )
    return findings


def check_overlay_registry() -> bool:
    try:
        findings = _findings()
    except DatabaseError as exc:
        typer.echo(f"FAIL  Overlay registry is UNVERIFIED: database schema read failed ({type(exc).__name__}).")
        return False
    for finding in findings:
        typer.echo(f"FAIL  {finding}")
    return not findings

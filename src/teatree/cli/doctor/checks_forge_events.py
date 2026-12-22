"""Forge delivery faults from the same bounded metrics the read-only MCP tool exposes."""

import typer
from django.db import DatabaseError


def check_forge_events() -> bool:
    from teatree.core.factory.gitlab_events_health import BACKLOG_WARNING
    from teatree.core.intake.forge_ingest_metrics import ForgeIngestMetrics

    try:
        metrics = ForgeIngestMetrics.read()
    except DatabaseError as exc:
        typer.echo(f"WARN  Forge-event intake UNVERIFIED: the delivery store could not be read ({exc!r}).")
        return True
    if metrics.dead_letters:
        typer.echo(
            f"FAIL  {metrics.dead_letters} forge delivery row(s) ({_by_forge(metrics.dead_letters_by_forge)}) "
            "exhausted their retries and sit dead-lettered; "
            "the handler for each keeps failing, so nothing acted on them."
        )
    if metrics.backlog_age_seconds is not None and metrics.backlog_age_seconds > BACKLOG_WARNING.total_seconds():
        typer.echo(
            f"WARN  The oldest unhandled forge delivery has waited {metrics.backlog_age_seconds // 60}m; "
            "no loop is admitted to handle it (check the active preset and the worker)."
        )
    if metrics.pending_app_repositories:
        typer.echo(
            f"WARN  {metrics.pending_app_repositories} repository row(s) reached by the GitHub App await confirmation; "
            "deliveries for them are stored and never handled until `github_app confirm-repos` confirms them."
        )
    if metrics.suspended_installations:
        typer.echo(
            f"WARN  {metrics.suspended_installations} GitHub App installation(s) suspended; "
            "no delivery from them is handled until they are unsuspended on GitHub."
        )
    return not metrics.dead_letters


def _by_forge(counts: dict[str, int]) -> str:
    return ", ".join(f"{forge} {count}" for forge, count in sorted(counts.items()))

"""Report tickets whose retrospective has stopped progressing before delivery.

A recorded transition into RETRO_RECORDED and the latest retrospective task provide
the activity dates. An aged ticket is advisory. Missing or unreadable evidence
makes the check unverified.
"""

from datetime import timedelta

import typer
from django.db.models import OuterRef, Q, Subquery
from django.db.models.functions import Greatest

from teatree.config.phase_names import phase_spellings

_LISTED = 10

#: A ticket that just recorded its retro has not failed to deliver yet — it is still running.
#: Only one that has had time to reach `mark_delivered()` and did not is evidence
#: of the stall this check reports.
_GRACE = timedelta(days=2)


def check_stale_retro_recorded() -> bool:
    """WARN once per RETRO_RECORDED ticket aged past `_GRACE`, oldest first."""
    from django.core.exceptions import ImproperlyConfigured
    from django.utils import timezone

    from teatree.core.models import Task, Ticket, TicketTransition
    from teatree.core.overlay_loader import get_all_overlays

    try:
        check_hooks = [overlay.doctor_checks for overlay in get_all_overlays().values()]
    except ImproperlyConfigured:
        check_hooks = []
    # Every check runs and prints its own lines, also after one that failed.
    results = [check() for hook in check_hooks if hook is not None for check in hook()]
    started_ok = all(results)
    cutoff = timezone.now() - _GRACE
    try:
        transitions = TicketTransition.objects.state_edges().filter(
            ticket_id=OuterRef("pk"), to_state=Ticket.State.RETRO_RECORDED
        )
        tasks = Task.objects.filter(ticket_id=OuterRef("pk"), phase__in=phase_spellings("retro"))
        observed = Ticket.objects.filter(state=Ticket.State.RETRO_RECORDED).annotate(
            retro_activity_at=Greatest(
                Subquery(transitions.order_by("-created_at").values("created_at")[:1]),
                Subquery(tasks.order_by("-created_at").values("created_at")[:1]),
            ),
        )
        rows = list(
            observed.filter(Q(retro_activity_at__lte=cutoff) | Q(retro_activity_at__isnull=True))
            .order_by("retro_activity_at", "pk")
            .values_list("pk", "retro_activity_at")
        )
    except Exception as exc:  # noqa: BLE001 — a doctor check must never crash the run
        typer.echo(f"WARN  Stale-retro-recorded scan UNVERIFIED: the ticket table could not be read ({exc!r}).")
        return False

    aged = [pk for pk, at in rows if at is not None]
    unknown = [pk for pk, at in rows if at is None]
    if aged:
        typer.echo(
            f"WARN  {len(aged)} ticket(s) sat in RETRO_RECORDED past the retro worker's expected window — "
            "the merge landed but `mark_delivered()` never fired. Re-dispatch the retro phase or "
            f"investigate `execute_retrospect` for each: {_listed(aged)}."
        )
    if unknown:
        typer.echo(
            f"WARN  Stale-retro-recorded scan UNVERIFIED: no retrospective activity date for {_listed(unknown)}."
        )
    return started_ok and not unknown


def _listed(pks: list[int]) -> str:
    sample = ", ".join(str(pk) for pk in pks[:_LISTED])
    return f"{sample} … and {len(pks) - _LISTED} more" if len(pks) > _LISTED else sample


__all__ = ["check_stale_retro_recorded"]

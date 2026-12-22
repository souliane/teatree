"""What a person did by hand on a ticket: cancels, clearances, and the merge-chain artifacts they made."""

from collections.abc import Sequence
from datetime import datetime

from django.db.models import Q

from teatree.core.cycle_time.timeline import engagements_for_tickets
from teatree.core.cycle_time.work_intervals import Engagement
from teatree.core.models import MergeClear, Rubric, TaskAttempt, Ticket
from teatree.core.models.task_cancel_source import count_recorded_cancels


def hand_cancels(ticket_id: int, start: datetime, end: datetime) -> int:
    rows = TaskAttempt.objects.filter(task__ticket_id=ticket_id).values_list("ended_at", "result")
    return count_recorded_cancels(((ended, result or {}) for ended, result in rows), start=start, merged_at=end)


def hand_clearances(ticket_id: int) -> list[int]:
    hands = [MergeClear.ActorKind.OWNER, MergeClear.ActorKind.HAND_SESSION]
    return list(
        MergeClear.objects.filter(ticket_id=ticket_id)
        .filter(Q(actor_kind__in=hands) | ~Q(expedite_authorizer=""))
        .values_list("pk", flat=True)
    )


def chain_artifact_times(ticket: Ticket) -> dict[str, datetime | None]:
    """When each of the four artifacts of the merge chain was recorded (``None``: it was never recorded)."""
    extra = ticket.extra or {}
    times: dict[str, datetime | None] = {"attestation": None, "rubric": None, "grades": None, "waiver": None}
    raw = extra.get("anti_vacuity_attestation")
    stamp = raw.get("at") if isinstance(raw, dict) else None
    if isinstance(stamp, str):
        times["attestation"] = datetime.fromisoformat(stamp)
    rubric = Rubric.objects.filter(ticket=ticket).order_by("-created_at").first()
    if rubric is not None:
        times["rubric"] = rubric.created_at
        times["grades"] = max((c.graded_at for c in rubric.criteria_set.all() if c.graded_at), default=None)
    waived = [
        datetime.fromisoformat(str(entry["waived_at"]))
        for entry in extra.get("rubric_waivers") or []
        if isinstance(entry, dict) and entry.get("waived_at")
    ]
    times["waiver"] = max(waived, default=None)
    return times


def made_by_hand(times: dict[str, datetime | None], engagements: Sequence[Engagement]) -> list[str]:
    """The recorded artifacts a person made: a waiver always is, the others when no factory task was running."""
    return [
        name
        for name, at in times.items()
        if at is not None and (name == "waiver" or not any(e.start <= at <= (e.end or at) for e in engagements))
    ]


def ticket_engagements(ticket_id: int) -> list[Engagement]:
    return [
        engagement
        for (each_id, _phase), rows in engagements_for_tickets([ticket_id]).items()
        if each_id == ticket_id
        for engagement in rows
    ]

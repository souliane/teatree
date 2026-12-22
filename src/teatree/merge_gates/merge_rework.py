"""One fix round per held head: a coding task carrying the complete list of what blocks the merge.

A ticket with no plan plans first: its planning task hands the list to the coding task it plans.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from django.db.models import QuerySet

from teatree.brief_fencing.untrusted_text import fence
from teatree.core.modelkit.phases import MERGE_FIX_ROUND_MARKER, merge_fix_round_key, phase_spellings
from teatree.core.models import Task, Ticket
from teatree.core.models.errors import InvalidTransitionError

REWORK_MARKER = MERGE_FIX_ROUND_MARKER


@dataclass(frozen=True, slots=True)
class MergeRework:
    task: Task | None
    detail: str = ""


def schedule_merge_rework(
    ticket: Ticket, *, url: str, head: str, lines: Sequence[str], guidance: str = ""
) -> MergeRework:
    marker = merge_fix_round_key(head)
    if scheduled := _rounds(ticket).filter(execution_reason__contains=marker).order_by("pk").last():
        return MergeRework(None, _failed_round(ticket, scheduled))
    reason = "\n".join(
        [
            f"{marker} {url} cannot merge at {head[:8]}. Fix EVERY item below in this one round and push once:",
            fence("merge gate findings", "\n".join(f"- {line}" for line in lines)),
            *([guidance] if guidance else []),
        ]
    )
    try:
        task = ticket.schedule_implementing("coding", reason=reason)
    except InvalidTransitionError as refused:
        return MergeRework(None, f"fix round: cannot schedule (ticket {ticket.state}): {refused}")
    if marker not in task.execution_reason:
        return MergeRework(None, f"fix round: coding task {task.pk} is already running on this ticket")
    return MergeRework(task)


def rounds_before(ticket: Ticket, head: str, *, since: datetime | None = None) -> int:
    earlier = _rounds(ticket).exclude(execution_reason__contains=merge_fix_round_key(head))
    return (earlier if since is None else earlier.filter(created_at__gt=since)).count()


def round_completed(ticket: Ticket, head: str) -> bool:
    return (
        _rounds(ticket)
        .filter(execution_reason__contains=merge_fix_round_key(head), status=Task.Status.COMPLETED)
        .exists()
    )


def _rounds(ticket: Ticket) -> QuerySet[Task]:
    return ticket.tasks.filter(phase__in=phase_spellings("coding"), execution_reason__contains=REWORK_MARKER)


def _failed_round(ticket: Ticket, scheduled: Task) -> str:
    if scheduled.status != Task.Status.FAILED:
        return ""
    cause = (
        scheduled.failure_reason.strip().splitlines()[0] if scheduled.failure_reason.strip() else "no reason recorded"
    )
    fate = f"a ticket in state {ticket.state} is not retried" if ticket.is_settled else "the recovery sweep retries it"
    return f"fix round: coding task {scheduled.pk} failed ({cause}); {fate}"

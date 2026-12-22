"""One investigation per halt: a debugging task minted before the admin's card is raised."""

import datetime as dt
from enum import StrEnum
from typing import TYPE_CHECKING

from django.utils import timezone

from teatree.core.modelkit.phases import normalize_phase, phase_spellings
from teatree.core.models import Task, TaskAttempt, Ticket
from teatree.core.models.errors import InvalidTransitionError, NoPlanArtifactError
from teatree.started_tickets import halts, handover, retry_mints

if TYPE_CHECKING:
    from teatree.started_tickets.verdict import Anchor

INVESTIGATION_KEY = "factory_started_ticket_investigation"


class Outcome(StrEnum):
    FIXED = "fixed"
    UNDECIDED = "undecided"


def start(ticket: Ticket, reason: str) -> str:
    try:
        task = handover.carry(ticket, lambda: ticket.schedule_implementing("debugging", reason=reason))
    except NoPlanArtifactError:
        task = handover.carry(ticket, lambda: retry_mints.plan_first(ticket, reason))
    except InvalidTransitionError as refused:
        return retry_mints.waits_out(refused)
    record(ticket, task)
    halts.supersede(halts.core_halts_of(ticket), f"investigating in task {task.pk}")
    return f"investigating: {task.phase} task {task.pk} carries the failure"


def record(ticket: Ticket, task: Task) -> None:
    """Remember the episode's investigation without restarting its attempt count."""
    ticket.merge_extra(set_keys={INVESTIGATION_KEY: {"task": task.pk, "at": timezone.now().isoformat()}})


def owed(ticket: Ticket, anchor: "Anchor | None") -> bool:
    """A reviewer is asked instead; an episode, which only an admin's answer starts, gets one investigation."""
    return ticket.role != Ticket.Role.REVIEWER and _task_pk(ticket, anchor) is None


def outcome(ticket: Ticket, anchor: "Anchor | None") -> Outcome | None:
    """How the episode's investigation ended; ``None`` while it runs or when none ran."""
    task = _task(ticket, anchor)
    return None if task is None else _outcome(task)


def finished(ticket: Ticket, anchor: "Anchor | None") -> TaskAttempt | None:
    """The last attempt of the episode's ended investigation: the halt the sweep owes the admin's card."""
    task = _task(ticket, anchor)
    if task is None or _outcome(task) is None:
        return None
    return task.attempts.effective().order_by("-pk").first()


def report(ticket: Ticket, anchor: "Anchor | None") -> str:
    """What the investigation wrote about itself (its question, else its summary): shown fenced, never classified."""
    task = _task(ticket, anchor)
    last = task.attempts.effective().order_by("-pk").first() if task is not None else None
    result = _result(last) if last is not None else {}
    return str(result.get("user_input_reason") or result.get("summary") or "").strip()


def why(attempt: TaskAttempt) -> str:
    """The halt read from the attempt's recorded failure only: model-written words are never classified."""
    if attempt.error.strip():
        return attempt.error.strip()
    return "it stopped to ask a question" if _result(attempt).get("needs_user_input") else "it recorded no result"


def _result(attempt: TaskAttempt) -> dict:
    return attempt.result if isinstance(attempt.result, dict) else {}


def _outcome(task: Task) -> Outcome | None:
    if task.status in Task.Status.active():
        return None
    last = task.attempts.effective().order_by("-pk").first()
    if task.status != Task.Status.COMPLETED or last is None or last.outcome != TaskAttempt.Outcome.SUCCESS:
        return Outcome.UNDECIDED
    if _result(last).get("needs_user_input"):
        return Outcome.UNDECIDED
    return Outcome.FIXED


def started_at(ticket: Ticket, anchor: "Anchor | None") -> dt.datetime | None:
    """When the episode's investigation began: a halt raised before it is the one it answers."""
    return _recorded(ticket, anchor)[1]


def _task_pk(ticket: Ticket, anchor: "Anchor | None") -> int | None:
    return _recorded(ticket, anchor)[0]


def _recorded(ticket: Ticket, anchor: "Anchor | None") -> tuple[int | None, dt.datetime | None]:
    raw = (ticket.extra or {}).get(INVESTIGATION_KEY)
    if not isinstance(raw, dict) or not str(raw.get("task", "")).isdigit():
        return None, None
    try:
        at = dt.datetime.fromisoformat(str(raw.get("at")))
    except ValueError:
        return None, None
    return (None, None) if anchor is not None and at < anchor.at else (int(raw["task"]), at)


def _task(ticket: Ticket, anchor: "Anchor | None") -> Task | None:
    """The investigation's task; on a ticket planned first, the debugging task the planning task handed off to."""
    pk = _task_pk(ticket, anchor)
    task = Task.objects.filter(pk=pk).first() if pk is not None else None
    if task is None or normalize_phase(task.phase) != "planning":
        return task
    return task.child_tasks.filter(phase__in=phase_spellings("debugging")).order_by("pk").first() or task

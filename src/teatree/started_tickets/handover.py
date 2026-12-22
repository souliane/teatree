"""A recovery task of an author ticket continues the step before it: its session when it can, its plan in its brief."""

from collections.abc import Callable

from django.db import transaction
from django.db.models import Max

from teatree.agents.review_slot_evidence import PLAN_CAP_BYTES
from teatree.brief_fencing.untrusted_text import fence
from teatree.core.gates.plan_currency_gate import latest_plan_artifact
from teatree.core.modelkit.phases import IMPLEMENTING_PHASES, REVIEW_PHASES, normalize_phase
from teatree.core.models import Task, Ticket
from teatree.core.models.newest_task import newest_of

_PLAN_PHASES = IMPLEMENTING_PHASES | {"planning"}


def carry[Minted: Task | None](ticket: Ticket, mint: Callable[[], Minted]) -> Minted:
    """Run *mint*; a task it creates here, never one it found already in flight, continues the step before it.

    One transaction, so no worker can claim the task before its parent and brief are on it.
    """
    with transaction.atomic():
        newest = ticket.tasks.aggregate(newest=Max("pk"))["newest"] or 0
        task = mint()
        if task is not None and task.pk > newest and _continues(task):
            _continue(task, newest_of(ticket.tasks.filter(pk__lt=task.pk, attempts__isnull=False)))
    return task


def _continues(task: Task) -> bool:
    """A review stays cold and independent of the one before it; a reviewer ticket is left to its own scheduling."""
    return task.ticket.role == Ticket.Role.AUTHOR and normalize_phase(task.phase) not in REVIEW_PHASES


def _continue(task: Task, previous: Task | None) -> None:
    if previous is not None and _linked(task, previous):
        task.parent_task = previous
        task.session_continuation = _continuation(task, previous)
    if brief := _plan_brief(task):
        task.execution_reason = f"{task.execution_reason}\n{brief}".strip()
    task.save(update_fields=["parent_task", "session_continuation", "execution_reason"])


def _linked(task: Task, previous: Task) -> bool:
    """Across phases only an implementing phase takes the parent."""
    return _same_phase(task, previous) or normalize_phase(task.phase) in IMPLEMENTING_PHASES


def _same_phase(task: Task, previous: Task) -> bool:
    return normalize_phase(previous.phase) == normalize_phase(task.phase)


def _continuation(task: Task, previous: Task) -> str:
    """The parent's conversation continues only in the same phase and while core says it can be continued."""
    resumes = _same_phase(task, previous) and previous.continuation_on_requeue() != Task.SessionContinuation.FRESH
    return Task.SessionContinuation.PARENT if resumes else Task.SessionContinuation.FRESH


def _plan_brief(task: Task) -> str:
    """The recorded plan and the base it was written against, for the phases that work from it."""
    plan = latest_plan_artifact(task.ticket)
    if plan is None or not plan.plan_text.strip() or normalize_phase(task.phase) not in _PLAN_PHASES:
        return ""
    text = fence("recorded plan", plan.plan_text.strip(), cap=PLAN_CAP_BYTES)
    return f"Recorded plan (base {plan.base_sha or 'unrecorded'}); build on it, do not derive it again:\n{text}"

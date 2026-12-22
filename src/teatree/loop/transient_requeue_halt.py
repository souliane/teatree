"""Durable terminal failure handling for the transient requeue sweep."""

import logging
from functools import partial

from django.db import transaction

from teatree.agents.data_fence import fenced, shown_line
from teatree.core.forge_url import is_synthetic_ticket_url
from teatree.core.modelkit.phases import ARCHITECTURAL_REVIEW_PHASE, normalize_phase
from teatree.core.modelkit.task_failure_taxonomy import (
    HALT_STAMP,
    FailureKind,
    classify_failure,
    retries_spent,
    retry_bound,
)
from teatree.core.models import Task, TaskAttempt
from teatree.core.models.stall_escalation import route_record
from teatree.core.models.task_repair_queries import attempts_of_kind
from teatree.core.owner_dm.architectural_review_notice import FAILED_NOTICE_LIMIT, announce_failed
from teatree.core.repair_loop import RepairHalt, terminal_reason_fingerprint

logger = logging.getLogger(__name__)


def spent_retries_halt(task: Task, kind: str) -> str | None:
    """The halt reason once *task* has failed as *kind* more often than its recovery row retries, else ``None``."""
    bound = retry_bound(kind)
    if bound is None:
        return None
    spent = len(attempts_of_kind(task, kind))
    if not retries_spent(kind, failures=spent):
        return None
    return f"{FailureKind(kind).label} on {spent} attempts; its recovery retries {bound}."


def _is_review_anchor(task: Task) -> bool:
    return normalize_phase(task.phase) == ARCHITECTURAL_REVIEW_PHASE and is_synthetic_ticket_url(task.ticket.issue_url)


def _latest_attempt(task: Task) -> TaskAttempt | None:
    attempts = sorted(task.attempts.effective().all(), key=lambda attempt: attempt.pk)
    return attempts[-1] if attempts else None


def _latest_error(task: Task) -> str:
    if classify_failure(task.failure_reason) == FailureKind.CAPABILITY_MISSING:
        return task.failure_reason
    attempt = _latest_attempt(task)
    return (attempt.error if attempt is not None else "") or task.failure_reason


def _stamp_halt(task: Task, halt: RepairHalt | None = None) -> None:
    if HALT_STAMP in task.execution_reason:
        return
    detail = fenced("retry halt", halt.notice) if halt is not None and halt.notice else ""
    route = route_record(halt.stall if halt is not None else None)
    reason = "\n".join(filter(None, (task.execution_reason, HALT_STAMP, detail, route)))
    Task.objects.filter(pk=task.pk).update(execution_reason=reason)


def escalation_marker(task: Task) -> str:
    """Rebuild the halt-question key of an earlier format, for the question drain."""
    fingerprint = terminal_reason_fingerprint(_latest_error(task))
    phase = normalize_phase(task.phase)
    return f"repair-halt:{phase}:{fingerprint}"[:64]


def _escalate_once(task: Task, *, reason: str | RepairHalt) -> None:
    """Stamp a failed task for health reporting and announce terminal reviews."""
    error = _latest_error(task)
    halt = reason if isinstance(reason, RepairHalt) else RepairHalt(reason)
    logger.warning("Task %s stopped automatic retry: %s (latest error: %s)", task.pk, halt.notice, error)
    with transaction.atomic():
        _stamp_halt(task, halt)
        task.ticket.pop_task_thread(int(task.pk))
        if _is_review_anchor(task) and classify_failure(error) != FailureKind.CAPABILITY_MISSING:
            kind = FailureKind(classify_failure(error)).label
            stalled = halt.stall.route_first() if halt.stall else f"Task {task.pk} records the reason."
            failure = shown_line(f"{kind}: automatic recovery stalled. {stalled}", FAILED_NOTICE_LIMIT)
            transaction.on_commit(partial(announce_failed, task, failure), robust=True)

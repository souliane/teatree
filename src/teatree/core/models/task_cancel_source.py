"""The one writer of a cancel, and the reads of who issued it and what it meant, on the task's attempt history."""

import re
from collections.abc import Iterable, Mapping
from datetime import datetime

from django.db.models import Q
from django.utils import timezone

from teatree.core.modelkit.task_failure_taxonomy import CANCELLED_PREFIX, FailureKind
from teatree.core.models import Task, TaskAttempt

CANCEL_SOURCE_KEY = "cancel_source"
CANCEL_KIND_KEY = "cancel_kind"
REPLACED_BY_KEY = "replaced_by"
VIA_COORDINATOR_KEY = "via_coordinator"
STOP = "stop"
REPLACED_BY = "replaced_by"

#: A row its cancel settled.
CANCELLED_ROW = Q(status=Task.Status.FAILED, failure_kind=FailureKind.CANCELLED)


class CancelWithoutReasonError(ValueError):
    def __init__(self, task: Task) -> None:
        super().__init__(f"Task {task.pk} is not cancelled: say why with a reason, so no card has to ask.")


def record_cancel(
    task: Task, why: str, *, source: str, successor: int | None = None, via_coordinator: int | None = None
) -> None:
    """Cancel *task*: one attempt row says who cancelled it and whether work stops or task *successor* replaces it.

    *via_coordinator* is the coordinator whose stop reached *task* because it dispatched it: the run ends, nothing more.
    """
    if not why.strip():
        raise CancelWithoutReasonError(task)
    reason = f"{CANCELLED_PREFIX}{why.strip()}"
    TaskAttempt.objects.create(
        # no-usage: a cancel records a decision, not a run — nothing billed.
        task=task,
        ended_at=timezone.now(),
        exit_code=1,
        error=reason,
        result={
            "cancel_reason": reason,
            CANCEL_SOURCE_KEY: source,
            CANCEL_KIND_KEY: STOP if successor is None else REPLACED_BY,
            REPLACED_BY_KEY: successor,
            **({VIA_COORDINATOR_KEY: via_coordinator} if via_coordinator is not None else {}),
        },
    )
    task.fail(reason=reason, by_holder=False)


def _latest_cancel_attempt(task: Task) -> TaskAttempt | None:
    return TaskAttempt.objects.effective().filter(task=task, result__has_key=CANCEL_SOURCE_KEY).order_by("-pk").first()


def _latest_cancel(task: Task) -> Mapping[str, object]:
    attempt = _latest_cancel_attempt(task)
    return attempt.result if attempt is not None else {}


def cancel_kind(task: Task) -> str:
    """``stop`` or ``replaced_by`` for a cancel that said so; ``""`` for one recorded before cancels carried a kind."""
    return str(_latest_cancel(task).get(CANCEL_KIND_KEY) or "")


def replaced_by(task: Task) -> int | None:
    successor = _latest_cancel(task).get(REPLACED_BY_KEY)
    return successor if isinstance(successor, int) else None


def cancel_said_stop(task: Task) -> bool:
    """Whether the cancel said ``stop`` or named its successor, so nothing is carried on."""
    return bool(cancel_kind(task))


def settled_by_its_cancel(task: Task) -> str:
    """Why a cancel that said ``stop`` or ``replaced_by`` leaves nothing to carry on; ``""`` when it said neither."""
    if not cancel_said_stop(task):
        return ""
    successor = replaced_by(task)
    meant = f"task {successor} replaces it" if successor else "the work stops"
    return f"the cancel of task {task.pk} said {cancel_kind(task)}: {meant}, so nothing is carried on"


def owner_stopped_at(task: Task) -> datetime | None:
    """When the owner's stop ended *task*, while it still stands: its latest cancel, and the task still cancelled.

    A stop said to a coordinator ends the runs it dispatched and stops nothing after them.
    """
    cancel = _latest_cancel_attempt(task)
    if cancel is None or task.failure_kind != FailureKind.CANCELLED:
        return None
    result = cancel.result
    stopped = result.get(CANCEL_SOURCE_KEY) == "owner" and result.get(CANCEL_KIND_KEY) == STOP
    legacy_dispatch = re.fullmatch(
        rf"{re.escape(CANCELLED_PREFIX)}the owner said stop \(dispatched by coordinator task [0-9]+\)", cancel.error
    )
    return cancel.ended_at if stopped and VIA_COORDINATOR_KEY not in result and not legacy_dispatch else None


def operator_cancel_q() -> Q:
    return Q(error__startswith=CANCELLED_PREFIX) | Q(result__has_key=CANCEL_SOURCE_KEY)


def cancel_source(task: Task) -> str:
    return str(_latest_cancel(task).get(CANCEL_SOURCE_KEY) or "")


def count_recorded_cancels(
    rows: Iterable[tuple[datetime | None, Mapping[str, object]]], *, start: datetime | None, merged_at: datetime
) -> int:
    if start is None:
        return 0
    return sum(
        bool(result.get(CANCEL_SOURCE_KEY))
        for ended, result in rows
        if ended is not None and start <= ended <= merged_at
    )

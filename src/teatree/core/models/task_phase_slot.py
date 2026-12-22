from collections.abc import Callable, Collection
from typing import TYPE_CHECKING

from django.db import IntegrityError, models, transaction
from django.db.models import Q

from teatree.core.claim_liveness import RELEASED_CLAIM
from teatree.core.modelkit.phases import CANONICAL_PHASES, phase_spellings
from teatree.core.models.errors import InvalidTransitionError

if TYPE_CHECKING:
    from teatree.core.models.task import Task

_ACTIVE_PHASE_CONSTRAINT = "task_active_phase_unique"
_REOPENED_FIELDS = ("status", "failure_reason", "failure_kind", "session_continuation")


def active_phase_constraint(active: Collection[str]) -> models.UniqueConstraint:
    return models.UniqueConstraint(
        "ticket",
        models.Case(
            *(
                models.When(phase__in=spellings, then=models.Value(phase))
                for phase in sorted(CANONICAL_PHASES)
                if len(spellings := phase_spellings(phase)) > 1
            ),
            default=models.F("phase"),
        ),
        condition=Q(owns_phase_slot=True, parent_task__isnull=True, status__in=sorted(active)) & ~Q(phase=""),
        name=_ACTIVE_PHASE_CONSTRAINT,
    )


def reopen_phase_task(task: "Task") -> bool:
    if task.status != task.Status.FAILED:
        msg = f"Can only reopen failed tasks, got '{task.status}'"
        raise InvalidTransitionError(msg)
    if not _reopen_failed_task(task, automatic=False):
        return False
    task.refresh_from_db(fields=_REOPENED_FIELDS)
    return True


def retry_failed_phase(
    task: "Task", *, execution_reason: str | None = None, prepare: Callable[[], None] | None = None
) -> int:
    return int(_reopen_failed_task(task, automatic=True, execution_reason=execution_reason, prepare=prepare))


def _reopen_failed_task(
    task: "Task", *, automatic: bool, execution_reason: str | None = None, prepare: Callable[[], None] | None = None
) -> bool:
    failed = type(task).objects.filter(pk=task.pk, status=task.Status.FAILED)
    try:
        with transaction.atomic():
            if prepare is not None:
                if not failed.select_for_update().exists():
                    return False
                prepare()
            if automatic:
                # The sweep retains the failure and lets the queue drain admit the retry.
                updates = {} if execution_reason is None else {"execution_reason": execution_reason}
                return bool(
                    failed.update(
                        status=task.Status.PENDING,
                        session_continuation=task.continuation_on_requeue(),
                        **RELEASED_CLAIM,
                        **updates,
                    )
                )
            locked = failed.select_for_update().first()
            if locked is None:
                return False
            locked.status = task.Status.PENDING
            locked.failure_reason = ""
            locked.failure_kind = ""
            locked.session_continuation = locked.continuation_on_requeue()
            locked.save(update_fields=_REOPENED_FIELDS)
    except IntegrityError as exc:
        if getattr(getattr(exc.__cause__, "diag", None), "constraint_name", None) != _ACTIVE_PHASE_CONSTRAINT:
            raise
        return False
    return True

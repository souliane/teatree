"""Wait for a previous claim's live receipts before freezing the next run's directions."""

import logging
from datetime import timedelta

from django.db import DatabaseError, transaction
from django.utils import timezone

from teatree.agents.live_control import MAX_STEER_WAIT_SECONDS
from teatree.agents.runner_interruption import _record_checkpoint, _record_failure
from teatree.agents.usage_window import ParkOptions, _record_locked_park
from teatree.core.models import SessionCommand, Task, TaskAttempt
from teatree.core.models.task_claim_identity import claim_generation, locked_run_task
from teatree.core.models.usage_window_state import CHECKPOINT_PARKED_PREFIX
from teatree.core.task_dispatch import queue_walk_when_due

logger = logging.getLogger(__name__)

_SETTLING = f"{CHECKPOINT_PARKED_PREFIX}directions settling"
_RECEIPT_WINDOW = timedelta(seconds=MAX_STEER_WAIT_SECONDS)


def snapshot_task_directions(task: Task) -> tuple[str, ...] | TaskAttempt:
    try:
        with transaction.atomic():
            if locked_run_task(task, allow_unclaimed=True) is None:
                lost = f"lease lost for task {task.pk}: the directions were not loaded"
                return _record_failure(task, error=lost)  # no-usage: the run has not started, so no turn was billed
            reservations = SessionCommand.unsettled_work_directions(task).exclude(
                reservation_claim=claim_generation(task)
            )
            now = timezone.now()
            locked = list(reservations.select_for_update().values_list("pk", "created_at"))
            if locked and (deadline := max(created for _, created in locked) + _RECEIPT_WINDOW) > now:
                parked = _record_locked_park(
                    task, reason=_SETTLING, not_before=deadline, options=ParkOptions(provider_refused=False)
                )
                Task.objects.filter(pk=task.pk).update(admitted_at=None)
                task.admitted_at = None
                queue_walk_when_due(task)
                return parked
            if locked:
                reservations.filter(pk__in=[pk for pk, _created in locked]).update(
                    outcome=SessionCommand.UNKNOWN_DELIVERY, reservation_claim=""
                )
            return tuple(SessionCommand.words_for_the_next_run(task))
    except DatabaseError:
        logger.warning("Task %s: deferring until its directions can be read", task.pk, exc_info=True)
        return _record_checkpoint(task, checkpoint="directions unavailable", usage=None)


@transaction.atomic
def wake_after_direction_settles(task_pk: int) -> None:
    task = Task.objects.select_for_update().filter(pk=task_pk, status=Task.Status.PENDING).first()
    if task is None or task.not_before is None:
        return
    latest = task.attempts.effective().order_by("-pk").first()
    if latest is None or latest.error != _SETTLING:
        return
    if not SessionCommand.unsettled_work_directions(task).exists():
        task.not_before = None
        Task.objects.filter(pk=task.pk).update(not_before=None)
        queue_walk_when_due(task)

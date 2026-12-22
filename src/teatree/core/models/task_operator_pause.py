"""Whether an operator paused a task, and the release of that pause."""

from django.db import transaction

from teatree.core.models.task import Task
from teatree.core.models.usage_window_state import OPERATOR_PAUSED_PREFIX


def _parked_by(task: Task, prefix: str) -> bool:
    latest_error = task.attempts.effective().order_by("-pk").values_list("error", flat=True).first()
    return bool(latest_error) and latest_error.startswith(prefix)


def is_operator_paused(task: Task) -> bool:
    return _parked_by(task, OPERATOR_PAUSED_PREFIX)


def release_operator_pause(task: Task) -> bool:
    with transaction.atomic():
        live = (
            Task.objects.select_for_update()
            .filter(pk=task.pk, status=Task.Status.PENDING, not_before__isnull=False)
            .first()
        )
        if live is None or not is_operator_paused(live):
            return False
        return bool(
            Task.objects.filter(pk=task.pk, status=Task.Status.PENDING, not_before=live.not_before).update(
                not_before=None
            )
        )

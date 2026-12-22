"""Why one named task could not be claimed or run right now."""

from django.utils import timezone

from teatree.core.managers_task_claim import claim_admission_block_reason
from teatree.core.models import Task, TaskAttempt
from teatree.core.models.usage_window_state import CHECKOUT_PARKED_PREFIX


def checkout_parked_reason(result: dict[str, str]) -> str:
    """The checkout refusal a ``work-next`` run was parked on, or ``""`` when the run went ahead."""
    attempt = TaskAttempt.objects.filter(pk=result.get("attempt_id") or None).first()
    if attempt is None or not attempt.error.startswith(CHECKOUT_PARKED_PREFIX):
        return ""
    return attempt.error.removeprefix(CHECKOUT_PARKED_PREFIX)


def unclaimable_reason(task_pk: int) -> str:
    """The first reason *task_pk* is not in ``Task.objects.claimable()``, or ``""`` when it is."""
    if blocked := claim_admission_block_reason():
        return f"no task may be claimed right now: {blocked}"
    task = Task.objects.select_related("ticket").filter(pk=task_pk).first()
    if task is None:
        return "no such task"
    now = timezone.now()
    if task.status not in Task.Status.active():
        return f"its status is {task.status}"
    if task.lease_expires_at is not None and task.lease_expires_at > now:
        holder = task.claimed_by or "another worker"
        return f"it is claimed by {holder} under a lease until {task.lease_expires_at.isoformat()}"
    if task.not_before is not None and task.not_before > now:
        return f"it is held until {task.not_before.isoformat()}"
    return task.ticket.work_wait_reason(phase=task.phase, now=now)

"""What the worker does with a dispatch whose child would start, or ended, without its bridge grant."""

from django.db import transaction
from django.db.models import OuterRef, Subquery
from django.utils import timezone

from teatree.agent_sandbox.dispatch_settlement import fail_dispatch, park_dispatch
from teatree.agents.attempt_recorder import AttemptUsage
from teatree.core.models import Task, TaskAttempt
from teatree.core.task_dispatch import admit_waiting_tasks, queue_walk_when_due
from teatree.ops.models import RunGrantDelivery

GRANT_RETRIES = 1
RETRY_SECONDS = 30
#: The pauses of a dispatch waiting for its grant: the last one repeats, and elapsed time never fails the task.
WAIT_SECONDS = (60, 120, 300)


def settle_grant_loss(
    task: Task,
    outcome: RunGrantDelivery.Outcome,
    reason: str,
    *,
    token_hash: str = "",
    usage: AttemptUsage | None = None,
) -> TaskAttempt:
    waiting = outcome is RunGrantDelivery.Outcome.DEFERRED
    retry = waiting or RunGrantDelivery.objects.losses(task) < GRANT_RETRIES
    seconds = RETRY_SECONDS
    if waiting:
        seconds = WAIT_SECONDS[min(RunGrantDelivery.objects.waits_since_delivery(task), len(WAIT_SECONDS) - 1)]
    row = RunGrantDelivery.objects.record_outcome(task, outcome, reason, token_hash=token_hash)
    if retry:
        attempt = park_dispatch(task, f"{reason}; starting again with a fresh grant", seconds=seconds, usage=usage)
    else:
        attempt = fail_dispatch(task, f"{RunGrantDelivery.FAILURE_PREFIX} {reason}", usage)
    RunGrantDelivery.objects.record_settlement(row, attempt)
    if waiting:
        # A seat kept from admission would hold the task back for the seat's whole window, past a shorter pause.
        Task.objects.filter(pk=task.pk).update(admitted_at=None)
        task.admitted_at = None
        queue_walk_when_due(task)
    return attempt


def wake_grant_waits() -> None:
    """A grant can be had again, so each task waiting for one starts now; its timed pause covers a failed wake."""
    transaction.on_commit(_start_waiting_tasks, robust=True)


def _start_waiting_tasks() -> None:
    newest = TaskAttempt.objects.effective().filter(task_id=OuterRef("pk")).order_by("-pk").values("pk")[:1]
    parked = Task.objects.filter(status=Task.Status.PENDING, not_before__gt=timezone.now())
    waits = RunGrantDelivery.objects.filter(outcome=RunGrantDelivery.Outcome.DEFERRED).values("attempt")
    waiting = parked.annotate(newest_attempt=Subquery(newest)).filter(newest_attempt__in=waits)
    if waiting.update(not_before=None, admitted_at=None):
        admit_waiting_tasks(at="bridge grant available")

"""When an attempt's run began working, and the start an attempt row is stamped with."""

from datetime import datetime
from typing import TYPE_CHECKING

from django.utils import timezone

from teatree.core.models.task_claim import claim_generation

if TYPE_CHECKING:
    from teatree.core.models.task import Task
    from teatree.core.models.task_attempt import TaskAttempt


def work_started_at(task: "Task") -> datetime | None:
    """When *task*'s latest run began working: its admission, else its claim; a wait for a seat is before it."""
    return task.admitted_at or task.claimed_at


def stamp_attempt_start(attempt: "TaskAttempt", *, adding: bool) -> None:
    if attempt.ended_at is not None and (attempt.started_at is None or attempt.started_at > attempt.ended_at):
        attempt.started_at = attempt.ended_at
    elif adding and attempt.started_at is None:
        attempt.started_at = timezone.now()
    # Only the supplied task carries the writer's claim. A fresh FK lookup can see its replacement.
    if adding and attempt.ended_at is None and type(attempt).task.is_cached(attempt):
        attempt.claim_generation = claim_generation(attempt.task)

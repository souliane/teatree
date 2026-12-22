"""How a dispatch that cannot start ends: parked for a later try, or failed with a plain reason."""

from datetime import timedelta

from django.utils import timezone

from teatree.agents.attempt_recorder import AttemptUsage
from teatree.agents.runner_interruption import _record_failure
from teatree.agents.usage_window import ParkOptions, record_park
from teatree.core.models import LIMIT_PARKED_PREFIX, Task, TaskAttempt

#: How often a dispatch that cannot start yet is parked, and for how long each time, before it fails.
PARK_DEFERRALS = 3
PARK_SECONDS = 300


def park_dispatch(task: Task, reason: str, *, seconds: int, usage: AttemptUsage | None = None) -> TaskAttempt:
    return record_park(
        task,
        reason=f"{LIMIT_PARKED_PREFIX}{reason}",
        not_before=timezone.now() + timedelta(seconds=seconds),
        usage=usage,
        options=ParkOptions(provider_refused=False),
    )


def times_parked(task: Task, marker: str) -> int:
    parks = TaskAttempt.objects.filter(task=task, error__contains=marker)
    return parks.park_observations()


def fail_dispatch(task: Task, error: str, usage: AttemptUsage | None = None) -> TaskAttempt:
    return _record_failure(task, error=error, usage=usage)

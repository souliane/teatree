"""What the run after an interrupted one is told about the work its checkout still holds."""

from django.db.models import Q

from teatree.core.modelkit.task_failure_taxonomy import LEASE_LAPSED_PREFIX
from teatree.core.models import Task
from teatree.core.models.task_attempt import PARK_ERROR_Q
from teatree.core.models.usage_window_state import (
    DEPLOY_CHECKPOINT_PARK_PREFIX,
    LEASE_LOSS_PARK_PREFIX,
    OPERATOR_PAUSED_PREFIX,
)

CHECKPOINT_CARRYOVER_HEADER = "A deploy checkpoint parked the previous run on this task; this run takes it over."
OPERATOR_PAUSE_CARRYOVER_HEADER = "An operator paused the previous run on this task; this run takes it over."
LEASE_LAPSE_CARRYOVER_HEADER = (
    "The previous run on this task ended when its model access lease ran out; this run takes it over."
)
LEASE_LOSS_CARRYOVER_HEADER = "The previous run on this task lost its lease to run it; this run takes it over."
_HEADER_BY_ERROR_PREFIX = {
    DEPLOY_CHECKPOINT_PARK_PREFIX: CHECKPOINT_CARRYOVER_HEADER,
    LEASE_LOSS_PARK_PREFIX: LEASE_LOSS_CARRYOVER_HEADER,
    OPERATOR_PAUSED_PREFIX: OPERATOR_PAUSE_CARRYOVER_HEADER,
    LEASE_LAPSED_PREFIX: LEASE_LAPSE_CARRYOVER_HEADER,
}


def checkpoint_carryover_lines(task: Task) -> list[str]:
    """The brief lines for a run that follows an interrupted one, or none when the last run ended another way."""
    # Other parks (a full lane, an admission refusal) ran nothing, so they sit between the interruption and this run.
    interrupting = Q()
    for prefix in _HEADER_BY_ERROR_PREFIX:
        interrupting |= Q(error__startswith=prefix)
    last = task.attempts.effective().filter(~PARK_ERROR_Q | interrupting).order_by("-pk").first()
    header = next(
        (text for prefix, text in _HEADER_BY_ERROR_PREFIX.items() if last and last.error.startswith(prefix)), ""
    )
    if not header:
        return []
    return [
        "",
        header,
        "If this conversation does not already show that run's work, the checkout still holds it: read `git status`",
        "and `git log` in the worktree and continue from that state instead of starting over.",
    ]

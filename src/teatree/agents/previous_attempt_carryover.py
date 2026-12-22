"""What the run that follows an interrupted or refused one is told about the attempt it takes over."""

from teatree.agents.checkpoint_carryover import checkpoint_carryover_lines
from teatree.core.modelkit.task_failure_taxonomy import FailureKind
from teatree.core.models import Task, TaskAttempt


def previous_attempt_lines(task: Task) -> list[str]:
    return [*checkpoint_carryover_lines(task), *refused_landing_lines(task), *kept_work_lines(task)]


def kept_work_lines(task: Task) -> list[str]:
    kept = task.attempts.exclude(pushed_sha="").order_by("-pk").first()
    if kept is None:
        return []
    return [
        "",
        f"The previous run's checkout, uncommitted changes included, is on the remote: {kept.kept_ref}",
        f"at {kept.pushed_sha}.",
        "If this checkout lacks that work, fetch the ref and continue from it instead of starting over.",
    ]


def refused_landing_lines(task: Task) -> list[str]:
    """The refusal of a run whose work never landed: its retry reopens the row with no note of its own."""
    last = task.attempts.effective().order_by("-pk").first()
    if last is None or last.outcome != TaskAttempt.Outcome.REFUSAL:
        return []
    if last.failure_kind != FailureKind.LANDING_UNVERIFIED:
        return []
    return [
        "",
        f"The previous run on this task was refused before it was recorded: {last.error}",
        "Fix what it names in this checkout, then return the complete result envelope.",
    ]

"""Which review attempts stopped on a venue limit, and whether the same limit came back."""

from teatree.core.modelkit.task_failure_taxonomy import VENUE_LIMIT_PREFIX
from teatree.core.models import TaskAttempt
from teatree.core.repair_loop import STALL_REPEAT_THRESHOLD


def is_venue_limit(attempt: TaskAttempt) -> bool:
    return attempt.error.startswith(VENUE_LIMIT_PREFIX)


def reasons(attempt: TaskAttempt) -> list[str]:
    """The limits the reviewer returned, whole; a row that kept only its error text is read back from that."""
    limit = (attempt.result or {}).get("review_venue_limit")
    listed = limit.get("limits") if isinstance(limit, dict) else None
    if isinstance(listed, list) and listed and all(isinstance(reason, str) and reason.strip() for reason in listed):
        return listed
    return attempt.error.removeprefix(VENUE_LIMIT_PREFIX).split("; ")


def repeated(attempts: list[TaskAttempt]) -> bool:
    """The last two attempts are one venue limit twice: a third review changes nothing."""
    last_two = attempts[-STALL_REPEAT_THRESHOLD:]
    return (
        len(last_two) == STALL_REPEAT_THRESHOLD
        and all(is_venue_limit(attempt) for attempt in last_two)
        and len({attempt.error_fingerprint for attempt in last_two}) == 1
    )

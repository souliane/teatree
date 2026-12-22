"""Failures that say nothing about a ticket's work: the run never got to finish it, so a new plan cannot help."""

from teatree.core.modelkit.phases import normalize_phase, phase_spellings
from teatree.core.modelkit.task_failure_taxonomy import HALT_STAMP, VENUE_LIMITED, FailureKind, classify_failure
from teatree.core.models import Task, TaskAttempt, Ticket
from teatree.core.models.newest_task import newest_of

INFRASTRUCTURE_KINDS = frozenset(
    {
        FailureKind.INTERRUPTED,
        FailureKind.CHECKPOINT_INTERRUPTED,
        FailureKind.HARNESS_CRASH,
        FailureKind.HARNESS_CONTROL_TIMEOUT,
        FailureKind.HARNESS_REFUSED,
        FailureKind.OUTAGE,
        FailureKind.HEAD_SUPERSEDED,
        FailureKind.DATABASE_LOCKED,
        FailureKind.LEASE_LOST,
        FailureKind.LEASE_EXPIRED,
        FailureKind.RESUME_REFUSED,
        FailureKind.RESULT_ERROR,
        FailureKind.USAGE_LIMIT_PARKED,
        FailureKind.NO_SANDBOX_SLOT,
        FailureKind.ADMISSION_HELD,
        FailureKind.CHECKOUT_PARKED,
        FailureKind.OPERATOR_PAUSED,
        FailureKind.REVIEW_HELD,
        FailureKind.CREDENTIAL_EXHAUSTED,
        FailureKind.PROVISION_FAILED,
    }
)

#: Runs stopped from outside before they could finish: they say nothing about any cause they were charged to.
KILLED_FROM_OUTSIDE = frozenset(
    {FailureKind.INTERRUPTED, FailureKind.CHECKPOINT_INTERRUPTED, FailureKind.LEASE_LOST, FailureKind.LEASE_EXPIRED}
)

_FAILED_OUTCOMES = frozenset(TaskAttempt.FAILED_OUTCOMES)

#: Phases no automatic step ever re-runs: only an admin's answer sends work back to them.
NEVER_RE_RUN = frozenset({"coding"})


def is_content_failure(attempt: TaskAttempt) -> bool:
    """A failed attempt that says something about the work itself, so a different plan might get past it."""
    return (
        attempt.outcome in _FAILED_OUTCOMES
        and not attempt.error.startswith(VENUE_LIMITED)
        and classify_failure(attempt.error) not in INFRASTRUCTURE_KINDS
    )


def killed_from_outside(attempt: TaskAttempt | None) -> bool:
    return attempt is not None and attempt.outcome in _FAILED_OUTCOMES and attempt.failure_kind in KILLED_FROM_OUTSIDE


def says_nothing_about_the_work(attempts: list[TaskAttempt]) -> bool:
    """Every failure in *attempts* was the venue's or the infrastructure's: the work was never judged."""
    return bool(attempts) and not any(is_content_failure(attempt) for attempt in attempts)


def halted_on_interruptions(task: Task, phase: str) -> bool:
    """Core stopped retrying *task*, of *phase*, because its runs kept being killed from outside."""
    latest = task.attempts.effective().order_by("-pk").first()
    return (
        normalize_phase(task.phase) == normalize_phase(phase)
        and HALT_STAMP in task.execution_reason
        and latest is not None
        and classify_failure(latest.error) == FailureKind.INTERRUPTED
    )


def nothing_to_judge(ticket: Ticket) -> bool:
    """The phase run never got to finish the work (this module's one list); a debugging run is not read."""
    newest = newest_of(ticket.tasks.exclude(phase__in=phase_spellings("debugging")))
    latest = newest.attempts.effective().order_by("-pk").first() if newest else None
    return latest is not None and says_nothing_about_the_work([latest])

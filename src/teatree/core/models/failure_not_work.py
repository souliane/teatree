"""Failures that say nothing about the work: like a park, neither a repair iteration nor a stall observation."""

import re

from teatree.core.modelkit.task_failure_taxonomy import (
    HARNESS_REFUSED_PREFIX,
    VENUE_LIMIT_PREFIX,
    FailureKind,
    classify_failure,
)
from teatree.llm.anthropic_limits import opens_with_credential_exhaustion, recoverable_exhaustion_cause


def spent_credential(error: str) -> bool:
    """A refused or drained credential: a blocker a person removes, never a failure of the work."""
    return opens_with_credential_exhaustion(error.removeprefix(HARNESS_REFUSED_PREFIX))


_BRANCH_ON_NO_REMOTE = re.compile(
    r"not (?:yet )?(?:on|pushed to|published (?:on|to)) (?:the |a |any )?(?:remote|forge)"
    r"|no remote (?:ref|branch)|needs a push",
    re.IGNORECASE,
)


def unpublished_branch_limit(error: str) -> bool:
    """A review that stopped only because its branch was on no remote: it judged nothing of the work."""
    if not error.startswith(VENUE_LIMIT_PREFIX):
        return False
    return all(_BRANCH_ON_NO_REMOTE.search(reason) for reason in error.removeprefix(VENUE_LIMIT_PREFIX).split("; "))


def is_capacity_or_interruption(error: str) -> bool:
    """A window dip, a spent credential, a killed run, or a review of a branch nobody had pushed yet."""
    return (
        recoverable_exhaustion_cause(error) is not None
        or spent_credential(error)
        or classify_failure(error) == FailureKind.INTERRUPTED
        or unpublished_branch_limit(error)
    )

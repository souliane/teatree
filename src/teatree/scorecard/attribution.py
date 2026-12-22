"""The one closed table from a failure kind or a park to the class it is attributed to."""

from teatree.core.modelkit.task_failure_taxonomy import FailureKind
from teatree.core.models.usage_window_state import (
    CHECKPOINT_PARKED_PREFIX,
    LIMIT_PARKED_PREFIX,
    OPERATOR_PAUSED_PREFIX,
    REVIEW_HELD_PREFIX,
    WINDOW_HELD_PREFIX,
)
from teatree.scorecard.classes import CauseClass

_FACTORY_KINDS = (
    FailureKind.RECORDING_REFUSED,
    FailureKind.VENUE_LIMIT,
    FailureKind.RESULT_SCHEMA_INVALID,
    FailureKind.EVIDENCE_MISSING,
    FailureKind.REVIEW_UNRECORDABLE,
    FailureKind.PLAN_MISSING,
    FailureKind.PLAN_STALE,
    FailureKind.LANDING_UNVERIFIED,
    FailureKind.RUNTIME_CEILING,
    FailureKind.SUPERSEDED,
    FailureKind.AGENT_ABANDONED,
    FailureKind.NO_RESULT_ENVELOPE,
    FailureKind.RESULT_ERROR,
    FailureKind.RESUME_REFUSED,
    FailureKind.HARNESS_CRASH,
    FailureKind.HARNESS_CONFIG_INVALID,
    FailureKind.HARNESS_CONTROL_TIMEOUT,
    FailureKind.CLI_TOO_OLD_FOR_MODEL,
    FailureKind.PROVISION_FAILED,
    FailureKind.CREDENTIAL_MISSING,
    FailureKind.OVERLAY_UNKNOWN,
    FailureKind.HEAD_SUPERSEDED,
    FailureKind.CONTEXT_EXHAUSTED,
    FailureKind.CAPABILITY_MISSING,
    FailureKind.HARNESS_REFUSED,
    # Each park kind takes the class ``park_class`` gives its row.
    FailureKind.ADMISSION_HELD,
    FailureKind.CHECKOUT_PARKED,
)
_OWN_INFRA_KINDS = (
    FailureKind.USAGE_LIMIT_PARKED,
    FailureKind.NO_SANDBOX_SLOT,
    FailureKind.CHECKPOINT_INTERRUPTED,
    FailureKind.INTERRUPTED,
    FailureKind.CREDENTIAL_EXHAUSTED,
    FailureKind.LEASE_LOST,
    FailureKind.LEASE_EXPIRED,
    FailureKind.DATABASE_LOCKED,
)
_OUTAGE_KINDS = (FailureKind.OUTAGE, FailureKind.ISSUE_CLOSED, FailureKind.WINDOW_HELD)
_ADMIN_WAIT_KINDS = (FailureKind.TEST_LOGIN_REFUSED, FailureKind.OPERATOR_PAUSED)
_UNCLASSIFIED_KINDS = (
    FailureKind.UNRECORDED,
    FailureKind.UNCLASSIFIED,
    FailureKind.CANCELLED,
    FailureKind.REVIEW_HELD,
)

RULES: dict[str, CauseClass] = {
    **dict.fromkeys(_FACTORY_KINDS, CauseClass.FACTORY),
    **dict.fromkeys(_OWN_INFRA_KINDS, CauseClass.OWN_INFRA),
    **dict.fromkeys(_OUTAGE_KINDS, CauseClass.EXTERNAL_OUTAGE),
    **dict.fromkeys(_ADMIN_WAIT_KINDS, CauseClass.EXTERNAL_OWNER),
    **dict.fromkeys(_UNCLASSIFIED_KINDS, CauseClass.UNCLASSIFIED),
}

#: A cancelled task is also a person's touch on the ticket.
HUMAN_TOUCH_KINDS = frozenset({FailureKind.CANCELLED})

_PARK_RULES = (
    (OPERATOR_PAUSED_PREFIX, CauseClass.EXTERNAL_OWNER),
    (LIMIT_PARKED_PREFIX, CauseClass.OWN_INFRA),
    (CHECKPOINT_PARKED_PREFIX, CauseClass.OWN_INFRA),
    (REVIEW_HELD_PREFIX, CauseClass.UNCLASSIFIED),
    (WINDOW_HELD_PREFIX, CauseClass.EXTERNAL_OUTAGE),
)


def failure_class(kind: str) -> CauseClass:
    """The class of a failed task's kind; a kind no rule names is UNCLASSIFIED, never silently scored."""
    return RULES.get(str(kind), CauseClass.UNCLASSIFIED)


def park_class(error: str) -> CauseClass:
    """The class of a parked attempt: a pause is the owner's, a usage window the host's, a fence the factory's."""
    return next((cause for prefix, cause in _PARK_RULES if error.startswith(prefix)), CauseClass.FACTORY)

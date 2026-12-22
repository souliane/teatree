"""The closed rule table, with an oracle taken from the recorded blockers."""

import pytest

from teatree.core.modelkit.task_failure_taxonomy import FailureKind
from teatree.core.models.usage_window_state import (
    ADMISSION_HELD_PREFIX,
    CHECKPOINT_PARKED_PREFIX,
    LIMIT_PARKED_PREFIX,
    OPERATOR_PAUSED_PREFIX,
    WINDOW_HELD_PREFIX,
)
from teatree.scorecard.attribution import HUMAN_TOUCH_KINDS, RULES, failure_class, park_class
from teatree.scorecard.classes import CauseClass


class TestEveryFailureKindHasARule:
    def test_the_table_names_every_kind_and_nothing_else(self) -> None:
        assert set(RULES) == set(FailureKind.values)


@pytest.mark.parametrize(
    ("kind", "expected"),
    [
        (FailureKind.RESULT_SCHEMA_INVALID, CauseClass.FACTORY),
        (FailureKind.RECORDING_REFUSED, CauseClass.FACTORY),
        (FailureKind.LANDING_UNVERIFIED, CauseClass.FACTORY),
        (FailureKind.HARNESS_CRASH, CauseClass.FACTORY),
        (FailureKind.VENUE_LIMIT, CauseClass.FACTORY),
        (FailureKind.USAGE_LIMIT_PARKED, CauseClass.OWN_INFRA),
        (FailureKind.CHECKPOINT_INTERRUPTED, CauseClass.OWN_INFRA),
        (FailureKind.INTERRUPTED, CauseClass.OWN_INFRA),
        (FailureKind.LEASE_LOST, CauseClass.OWN_INFRA),
        (FailureKind.DATABASE_LOCKED, CauseClass.OWN_INFRA),
        (FailureKind.CONTEXT_EXHAUSTED, CauseClass.FACTORY),
        (FailureKind.CAPABILITY_MISSING, CauseClass.FACTORY),
        (FailureKind.ADMISSION_HELD, CauseClass.FACTORY),
        (FailureKind.CHECKOUT_PARKED, CauseClass.FACTORY),
        (FailureKind.OPERATOR_PAUSED, CauseClass.EXTERNAL_OWNER),
        (FailureKind.REVIEW_HELD, CauseClass.UNCLASSIFIED),
        (FailureKind.OUTAGE, CauseClass.EXTERNAL_OUTAGE),
        (FailureKind.UNRECORDED, CauseClass.UNCLASSIFIED),
        (FailureKind.CANCELLED, CauseClass.UNCLASSIFIED),
        ("a-kind-no-rule-names", CauseClass.UNCLASSIFIED),
    ],
)
def test_a_failure_kind_is_attributed_by_its_rule(kind: str, expected: CauseClass) -> None:
    assert failure_class(kind) is expected


def test_an_operator_cancelled_task_is_also_a_human_touch() -> None:
    assert {FailureKind.CANCELLED} == HUMAN_TOUCH_KINDS


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (f"{OPERATOR_PAUSED_PREFIX}the owner paused the factory", CauseClass.EXTERNAL_OWNER),
        (f"{LIMIT_PARKED_PREFIX}usage window", CauseClass.OWN_INFRA),
        (f"{CHECKPOINT_PARKED_PREFIX}deploy drain", CauseClass.OWN_INFRA),
        ("checkout parked on the fence", CauseClass.FACTORY),
        (f"{ADMISSION_HELD_PREFIX}measured occupancy bound reached (4)", CauseClass.FACTORY),
        (f"{WINDOW_HELD_PREFIX}run e2e for ticket 7 not before 2026-11-24T08:00+01:00", CauseClass.EXTERNAL_OUTAGE),
    ],
)
def test_a_park_is_attributed_by_its_recorded_cause(error: str, expected: CauseClass) -> None:
    assert park_class(error) is expected

"""A turn records who asked it; two turns answer the same admin only when both recorded the same identity."""

import pytest

from teatree.core.models.asker import asker_stamp, same_admin
from teatree.core.models.types import SlackAnswerContext
from teatree.types import AskerLevel


def test_the_stamp_records_the_level_and_the_identity_when_known() -> None:
    assert asker_stamp(AskerLevel.ADMIN, "U1") == {"asker_level": "admin", "asker_id": "U1"}
    assert asker_stamp(AskerLevel.ADMIN) == {"asker_level": "admin"}


@pytest.mark.parametrize(
    ("earlier", "current", "same"),
    [
        (asker_stamp(AskerLevel.ADMIN, "U1"), asker_stamp(AskerLevel.ADMIN, "U1"), True),
        (asker_stamp(AskerLevel.ADMIN, "U1"), asker_stamp(AskerLevel.ADMIN, "U2"), False),
        (asker_stamp(AskerLevel.ADMIN), asker_stamp(AskerLevel.ADMIN), False),
        (asker_stamp(AskerLevel.ADMIN), asker_stamp(AskerLevel.ADMIN, "U1"), False),
        (asker_stamp("colleague", "U1"), asker_stamp(AskerLevel.ADMIN, "U1"), False),
    ],
)
def test_two_turns_answer_one_admin_only_by_the_same_recorded_identity(
    earlier: SlackAnswerContext, current: SlackAnswerContext, *, same: bool
) -> None:
    assert same_admin(earlier, current) is same

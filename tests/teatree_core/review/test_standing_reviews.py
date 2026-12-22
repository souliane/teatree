"""A reviewer's later verdict replaces the earlier one; a comment or a draft leaves it standing."""

import pytest

from teatree.core.review.standing_reviews import is_approval, standing_reviews
from teatree.types import RawAPIDict

REVIEWER: RawAPIDict = {"login": "Reviewer"}


@pytest.mark.parametrize(
    ("later", "still_approved"),
    [
        pytest.param({"body": "a line comment"}, True, id="comment-without-state"),
        pytest.param({"state": "COMMENTED"}, True, id="comment-review"),
        pytest.param({"state": "PENDING"}, True, id="draft"),
        pytest.param({"state": "CHANGES_REQUESTED"}, False, id="changes-requested"),
        pytest.param({"state": ""}, False, id="blank-state"),
        pytest.param({"state": None}, False, id="null-state"),
        pytest.param({"state": "SUPERSEDED"}, False, id="unknown-state"),
    ],
)
def test_a_later_review_withholds_the_approval_unless_it_is_a_comment_or_a_draft(
    later: RawAPIDict, *, still_approved: bool
) -> None:
    standing = standing_reviews([{"user": REVIEWER, "state": "APPROVED"}, {"user": REVIEWER, **later}])

    assert is_approval(standing["reviewer"]) is still_approved

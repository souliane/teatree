"""The screen knows a merge request's own text by the actions the publish path names it with."""

from teatree.core.colleague_actions import MERGE_REQUEST_TEXT_ACTIONS
from teatree.core.publishing.publish import PublishKind


def test_they_are_the_publishes_of_a_merge_requests_title_and_description() -> None:
    assert {f"publish-{kind}" for kind in (PublishKind.PR_BODY, PublishKind.PR_TITLE)} == MERGE_REQUEST_TEXT_ACTIONS

import logging
from unittest.mock import Mock, patch

import httpx
import pytest

from teatree.core.publishing.forge_head import ForgeHeadUnreadableError
from teatree.forge_client.github_pull_request import GitHubPullRequest
from teatree.forge_client.gitlab_merge_request import GitLabMergeRequest, MergeRequestUnreadableError
from teatree.seam_default.merge_request_facet import MergeRequestHooks

_URL = "https://gitlab.com/example-group/example-product/-/merge_requests/12"
_PULL = "https://github.com/example-group/example-product/pull/12"
_HEAD = "c" * 40


def _car_read(**answer: object) -> Mock:
    return Mock(return_value=Mock(train_car=Mock(**answer)))


def test_the_train_car_hook_names_the_requests_own_car() -> None:
    with patch.object(GitLabMergeRequest, "for_url", _car_read(return_value={"id": 41, "status": "idle"})):
        assert MergeRequestHooks.train_car(_URL) == "41"


def test_the_train_car_hook_names_no_car_when_the_request_has_none() -> None:
    with patch.object(GitLabMergeRequest, "for_url", _car_read(return_value=None)):
        assert MergeRequestHooks.train_car(_URL) == ""


def test_a_failed_train_car_read_is_told_from_no_car_and_says_why(caplog: pytest.LogCaptureFixture) -> None:
    failures = [httpx.ReadTimeout("slow"), MergeRequestUnreadableError(_URL, "merge train car")]
    for failure in failures:
        caplog.clear()
        with (
            patch.object(GitLabMergeRequest, "for_url", _car_read(side_effect=failure)),
            caplog.at_level(logging.WARNING, logger="teatree.seam_default.merge_request_facet"),
        ):
            assert MergeRequestHooks.train_car(_URL) is None
        [warned] = caplog.records
        assert _URL in warned.getMessage()


_FORGES = [(_URL, GitLabMergeRequest), (_PULL, GitHubPullRequest)]


@pytest.mark.parametrize(("url", "request_class"), _FORGES)
def test_the_approval_hook_reads_the_request_on_its_own_forge(url: str, request_class: type) -> None:
    live = Mock()
    with (
        patch.object(request_class, "for_url", return_value=live) as read,
        patch(
            "teatree.approvals.colleague_approval.colleague_approver_at",
            side_effect=lambda request, head: "a-colleague" if (request, head) == (live, _HEAD) else "",
        ),
    ):
        assert MergeRequestHooks.approved_at_head(url, _HEAD) == "a-colleague"

    read.assert_called_once_with(url)


@pytest.mark.parametrize(("url", "request_class"), _FORGES)
@pytest.mark.parametrize("failure", [httpx.ReadTimeout("slow"), MergeRequestUnreadableError(_URL, "approvals")])
def test_the_approval_hook_says_when_the_forge_cannot_answer(url: str, request_class: type, failure: Exception) -> None:
    with patch.object(request_class, "for_url", side_effect=failure), pytest.raises(ForgeHeadUnreadableError):
        MergeRequestHooks.approved_at_head(url, _HEAD)

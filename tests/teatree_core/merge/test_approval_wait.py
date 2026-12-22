from unittest.mock import MagicMock

import httpx
import pytest

from teatree.core.backend_protocols import ApprovalState
from teatree.core.merge.approval_wait import UNREADABLE, waiting_for

URL = "https://gitlab.com/example-group/skills/-/merge_requests/375"


def _host(state: ApprovalState, *, author: str = "alex.doe") -> MagicMock:
    host = MagicMock()
    host.get_mr_approvals.return_value = state
    host.fetch_pr_author.return_value = author
    return host


def _state(left: int, eligible: list[str] | None = None) -> ApprovalState:
    state = ApprovalState(approvals_left=left, approved_by=[], unresolved_resolvable=0)
    if eligible is not None:
        state["eligible_approvers"] = eligible
    return state


def test_it_names_the_group_and_the_people_who_may_approve_and_never_the_author() -> None:
    host = _host(_state(1, ["group example-group", "Alex.Doe", "jamie.roe"]))

    text = waiting_for(host, URL)

    assert text == "1 approval from group example-group, jamie.roe; its author cannot give it"
    host.get_mr_approvals.assert_called_once_with(repo="example-group/skills", pr_iid=375)


def test_it_says_so_when_the_forge_lists_nobody_who_may_approve() -> None:
    assert "an eligible approver the forge does not list" in waiting_for(_host(_state(2)), URL)


def test_it_says_nothing_is_owed_once_the_threshold_is_met() -> None:
    assert waiting_for(_host(_state(0, ["group example-group"])), URL) == "no approval is owed"


@pytest.mark.parametrize(
    "failure", [httpx.ReadTimeout("slow"), httpx.HTTPStatusError("403", request=MagicMock(), response=MagicMock())]
)
def test_an_unreadable_forge_is_stated_never_left_empty(failure: Exception) -> None:
    host = _host(_state(1))
    host.get_mr_approvals.side_effect = failure

    assert waiting_for(host, URL) == UNREADABLE


def test_an_author_the_forge_does_not_name_is_stated_unreadable_rather_than_risking_naming_them() -> None:
    host = _host(_state(1, ["group example-group", "alex.doe"]), author="")

    assert waiting_for(host, URL) == UNREADABLE


def test_a_url_that_is_not_a_merge_request_is_stated_unreadable() -> None:
    assert waiting_for(_host(_state(1)), "https://gitlab.com/example-group/skills") == UNREADABLE

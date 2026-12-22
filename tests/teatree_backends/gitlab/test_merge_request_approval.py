"""Every GitLab approval goes out through one sender: its endpoint, the head it binds, and the owner's gate."""

import pytest

from teatree.backends.gitlab.merge_request_approval import MergeRequestApproval, MergeRequestNotOpenError
from teatree.core.merge.bound_token import GatedWrite, sends_the_gated_write

_PROJECT_PATH = "projects/group%2Fapp"
_PROJECT = "group/app"
_IID = 7
_HEAD = "abc123"
_ENDPOINT = "projects/group%2Fapp/merge_requests/7/approve"


def _open() -> dict[str, object]:
    return {"state": "opened", "draft": False}


class _Post:
    def __init__(self) -> None:
        self.calls: list[tuple[object, ...]] = []
        self.gated: list[bool] = []

    def __call__(self, *args: object) -> int:
        self.calls.append(args)
        self.gated.append(sends_the_gated_write(GatedWrite.APPROVE, _PROJECT, _IID, _HEAD))
        return 201


def test_an_approval_of_a_head_posts_that_head_as_its_sha() -> None:
    post = _Post()

    assert MergeRequestApproval(_PROJECT_PATH, _IID, _HEAD).send(post, read=_open) == 201
    assert post.calls == [(_ENDPOINT, {"sha": _HEAD})]


def test_an_approval_of_no_head_posts_no_body() -> None:
    post = _Post()

    MergeRequestApproval(_PROJECT_PATH, _IID).send(post, read=_open)

    assert post.calls == [(_ENDPOINT,)]


def test_the_owners_own_login_sends_the_one_approval_the_review_gate_decided_and_no_later_one() -> None:
    post = _Post()
    approval = MergeRequestApproval(_PROJECT_PATH, _IID, _HEAD)

    approval.send(post, read=_open, as_owner_of=_PROJECT)
    approval.send(post, read=_open)

    assert post.gated == [True, False]


def test_any_other_approval_is_not_marked_for_the_write_guard() -> None:
    post = _Post()

    MergeRequestApproval(_PROJECT_PATH, _IID, _HEAD).send(post, read=_open)

    assert post.gated == [False]


def test_the_gated_approval_is_admitted_once_however_often_it_is_checked_in_its_scope() -> None:
    checks: list[bool] = []

    def post(*_args: object) -> int:
        checks.extend(sends_the_gated_write(GatedWrite.APPROVE, _PROJECT, _IID, _HEAD) for _ in range(2))
        return 201

    MergeRequestApproval(_PROJECT_PATH, _IID, _HEAD).send(post, read=_open, as_owner_of=_PROJECT)

    assert checks == [True, False]


@pytest.mark.parametrize(
    "detail",
    [{"state": "merged"}, {"state": "closed"}, {"state": "opened", "draft": True}, {}],
    ids=["merged", "closed", "a draft", "an unreadable state"],
)
def test_an_approval_of_a_merge_request_that_does_not_read_open_posts_nothing(detail: dict[str, object]) -> None:
    post = _Post()

    with pytest.raises(MergeRequestNotOpenError, match="the merge request is not open"):
        MergeRequestApproval(_PROJECT_PATH, _IID, _HEAD).send(post, read=lambda: detail)

    assert post.calls == []

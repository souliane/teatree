"""GitHub thread counts and the displayed conversations require a complete read."""

import pytest

from teatree.backends.github import GitHubCodeHost
from teatree.backends.github.review_threads import count_unresolved_review_threads
from teatree.core.review.posted_threads import posted_threads
from tests._github_api_fake import TOKEN, FakeGitHub

_REPO = "example/project"
_DONE = {"hasNextPage": False}
_RESOLVED = {"id": "T1", "isResolved": True, "comments": {"nodes": [{"body": "Checked."}]}}


def _response(nodes: list[object], page_info: object) -> dict[str, object]:
    page = {"nodes": nodes, "pageInfo": page_info}
    return {"data": {"repository": {"pullRequest": {"reviewThreads": page}}}}


@pytest.mark.parametrize(
    "reply",
    [
        _response([], None),
        _response([], {"hasNextPage": "false"}),
        _response([None], _DONE),
        _response([{**_RESOLVED, "id": ""}], _DONE),
        _response([{**_RESOLVED, "isResolved": None}], _DONE),
        _response([{**_RESOLVED, "isResolved": 0}], _DONE),
        {**_response([], _DONE), "errors": [{"message": "Could not read conversation state"}]},
    ],
)
def test_incomplete_thread_evidence_cannot_report_zero_or_an_empty_list(reply: dict[str, object]) -> None:
    with FakeGitHub(graphql=lambda _query, _variables: reply).serving():
        assert count_unresolved_review_threads(repo=_REPO, pr_iid=7, token=TOKEN) is None
        with pytest.raises(RuntimeError, match="Cannot read the review threads"):
            GitHubCodeHost(token=TOKEN).list_review_threads(repo=_REPO, pr_iid=7)


def test_the_same_thread_on_successive_pages_is_not_two_open_discussions() -> None:
    unresolved = {**_RESOLVED, "isResolved": False}

    def query(_document: str, variables: dict[str, object]) -> object:
        info = _DONE if variables["after"] else {"hasNextPage": True, "endCursor": "next"}
        return _response([unresolved], info)

    with FakeGitHub(graphql=query).serving():
        assert count_unresolved_review_threads(repo=_REPO, pr_iid=7, token=TOKEN) is None


def test_a_repeated_cursor_stops_at_the_first_page_that_cannot_advance() -> None:
    cursors: list[object] = []

    def query(_document: str, variables: dict[str, object]) -> object:
        cursors.append(variables["after"])
        return _response([], {"hasNextPage": True, "endCursor": "stuck"})

    with FakeGitHub(graphql=query).serving():
        assert count_unresolved_review_threads(repo=_REPO, pr_iid=7, token=TOKEN) is None
    assert cursors == [None, "stuck"]


def test_a_known_reviewers_existing_thread_is_recognized_from_the_queried_fields() -> None:
    def query(document: str, _variables: dict[str, object]) -> object:
        note: dict[str, object] = {"body": "Check the last row.", "path": "rows.py", "line": 2}
        if "username: login" in document:
            note["author"] = {"username": "reviewer"}
        return _response([{**_RESOLVED, "comments": {"nodes": [note]}}], _DONE)

    fake = FakeGitHub(graphql=query)
    fake.answer("GET", f"/repos/{_REPO}/pulls/7/reviews?per_page=100", [])
    with fake.serving():
        threads = GitHubCodeHost(token=TOKEN).list_review_threads(repo=_REPO, pr_iid=7)
    [existing] = posted_threads(
        threads, own_authors=frozenset({"reviewer"}), pr_url=f"https://github.com/{_REPO}/pull/7"
    )
    assert existing.ours


@pytest.mark.parametrize("opening_note", [None, {"body": None}])
def test_an_unreadable_opening_note_is_not_a_displayable_discussion(opening_note: object) -> None:
    thread = {**_RESOLVED, "comments": {"nodes": [opening_note]}}
    with FakeGitHub(graphql=lambda _q, _v: _response([thread], _DONE)).serving():
        assert count_unresolved_review_threads(repo=_REPO, pr_iid=7, token=TOKEN) == 0
        with pytest.raises(TypeError, match="Malformed review threads"):
            GitHubCodeHost(token=TOKEN).list_review_threads(repo=_REPO, pr_iid=7)

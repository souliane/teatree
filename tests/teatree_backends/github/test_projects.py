"""Intake follows a GitHub Projects v2 board's order when the overlay names one; else its issues stay unranked.

The board and the search are served in memory through the pooled forge session; owners, boards and issues are invented.
"""

from urllib.parse import quote_plus

import pytest

from teatree.backends.github import GitHubCodeHost
from teatree.core.intake.queue_order import ProjectBoard, in_board_order, project_board
from teatree.core.overlay import OverlayConfig
from teatree.types import BOARD_RANK_KEY, RawAPIDict
from tests._github_api_fake import TOKEN, FakeGitHub, GraphqlAnswer

SLUG = "example-owner/example-repo"
BOT = "factory-bot"
BOARD = ProjectBoard("example-owner", 4)


def _url(number: int) -> str:
    return f"https://github.com/{SLUG}/issues/{number}"


def _page(urls: list[str | None], *, after: str | None) -> RawAPIDict:
    nodes = [{"content": {"url": url} if url else {}} for url in urls]
    info = {"hasNextPage": after is not None, "endCursor": after}
    return {"data": {"repositoryOwner": {"projectV2": {"items": {"pageInfo": info, "nodes": nodes}}}}}


def _board_of_two_pages(_query: str, variables: dict[str, object]) -> object:
    if variables.get("after") is None:
        return _page([_url(3), None, _url(1)], after="cursor-1")
    return _page([_url(2)], after=None)


def _serving_search(fake: FakeGitHub, *numbers: int) -> None:
    items = [{"number": number, "html_url": _url(number)} for number in numbers]
    terms = quote_plus(f"is:issue is:open assignee:{BOT} repo:{SLUG}")
    fake.answer("GET", f"/search/issues?q={terms}&per_page=100", {"total_count": len(items), "items": items})


def test_issues_on_the_board_take_their_place_across_its_pages_and_the_rest_come_last() -> None:
    fake = FakeGitHub(graphql=_board_of_two_pages)
    _serving_search(fake, 1, 2, 3, 9)

    with fake.serving():
        listed = GitHubCodeHost(token=TOKEN, board=BOARD).list_assigned_issues(assignee=BOT, repo_slugs=(SLUG,))

    ordered = [(issue["number"], issue.get(BOARD_RANK_KEY)) for issue in in_board_order(listed, overlay="")]
    assert ordered == [(3, 0), (1, 2), (2, 3), (9, None)]


@pytest.mark.parametrize(
    "answer",
    [
        lambda _query, _variables: {"data": {"repositoryOwner": None}, "errors": [{"message": "an invented error"}]},
        lambda _query, _variables: {"data": {"repositoryOwner": {}}},
    ],
    ids=["board-refused", "no-board-under-the-owner"],
)
def test_a_board_that_cannot_be_read_leaves_every_issue_listed_and_unranked(answer: GraphqlAnswer) -> None:
    fake = FakeGitHub(graphql=answer)
    _serving_search(fake, 1, 2)

    with fake.serving():
        listed = GitHubCodeHost(token=TOKEN, board=BOARD).list_assigned_issues(assignee=BOT, repo_slugs=(SLUG,))

    assert [(issue["number"], BOARD_RANK_KEY in issue) for issue in listed] == [(1, False), (2, False)]


def test_with_no_board_named_no_board_is_read() -> None:
    fake = FakeGitHub()
    _serving_search(fake, 1)

    with fake.serving():
        listed = GitHubCodeHost(token=TOKEN).list_assigned_issues(assignee=BOT, repo_slugs=(SLUG,))

    assert BOARD_RANK_KEY not in listed[0]
    assert not any("/graphql" in target for target in fake.targets)


@pytest.mark.parametrize(
    ("owner", "number", "board"),
    [("", 0, None), ("example-owner", 0, None), ("", 4, None), ("example-owner", 4, BOARD)],
    ids=["unset", "no-number", "no-owner", "named"],
)
def test_an_overlay_names_a_board_only_with_its_owner_and_number(owner: str, number: int, board: object) -> None:
    config = OverlayConfig(github_project_owner=owner, github_project_number=number)

    assert project_board(config) == board


def _assigned_with_board(answer: GraphqlAnswer) -> list[tuple[int, object]]:
    fake = FakeGitHub(graphql=answer)
    _serving_search(fake, 1, 2, 3)
    with fake.serving():
        issues = GitHubCodeHost(token=TOKEN, board=BOARD).list_assigned_issues(assignee=BOT, repo_slugs=(SLUG,))
    return [(issue["number"], issue.get(BOARD_RANK_KEY)) for issue in in_board_order(issues, overlay="")]


def test_a_board_longer_than_the_page_limit_keeps_known_places_and_warns(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr("teatree.backends.github.projects._MAX_PAGES", 1)
    assert _assigned_with_board(_board_of_two_pages) == [(3, 0), (1, 2), (2, None)]
    assert "example-owner#4" in caplog.text and "unranked" in caplog.text


@pytest.mark.parametrize(
    "tail",
    [
        {"pageInfo": {"hasNextPage": False}},
        {"nodes": []},
        {"nodes": [], "pageInfo": {"hasNextPage": "false"}},
        {"nodes": [], "pageInfo": {"hasNextPage": True, "endCursor": None}},
    ],
    ids=["missing-nodes", "missing-page-info", "invalid-has-next", "missing-cursor"],
)
def test_a_malformed_later_page_keeps_search_order_without_claiming_partial_ranks(tail: RawAPIDict) -> None:
    def answer(_query: str, variables: dict[str, object]) -> object:
        if variables["after"] is None:
            return _page([_url(3)], after="next")
        return {"data": {"repositoryOwner": {"projectV2": {"items": tail}}}}

    assert _assigned_with_board(answer) == [(1, None), (2, None), (3, None)]


def test_a_cursor_cycle_is_reported_as_unreadable_on_its_first_repeated_cursor() -> None:
    reads = []

    def answer(_query: str, variables: dict[str, object]) -> object:
        reads.append(variables["after"])
        return _page([_url(3)], after="b" if variables["after"] == "a" else "a")

    assert _assigned_with_board(answer) == [(1, None), (2, None), (3, None)]
    assert reads == [None, "a", "b"]

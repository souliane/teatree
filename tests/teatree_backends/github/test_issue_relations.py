"""GitHub issue references and directed dependencies as the ticket assessment reads them."""

import pytest

from teatree.backends.github import GitHubCodeHost
from teatree.backends.github.issue_relations import closes_issue
from teatree.utils.run import CommandFailedError
from tests._github_api_fake import TOKEN, FakeGitHub


@pytest.mark.parametrize(
    ("body", "pull_repo"),
    [
        ("Fixes #12", "acme/app"),
        ("This resolves acme/app#12.", "acme/tools"),
        ("Closes https://github.com/acme/app/issues/12", "acme/tools"),
    ],
)
def test_a_closing_reference_to_this_issue_closes_it(body: str, pull_repo: str) -> None:
    assert closes_issue(body, issue_repo="acme/app", number="12", pull_repo=pull_repo)


@pytest.mark.parametrize(
    ("body", "pull_repo"),
    [
        ("Related to #12", "acme/app"),
        ("See acme/app#12 for context", "acme/tools"),
        ("Fixes #12", "acme/tools"),
        ("Fixes #123", "acme/app"),
    ],
)
def test_a_mention_or_another_issue_does_not_close_it(body: str, pull_repo: str) -> None:
    assert not closes_issue(body, issue_repo="acme/app", number="12", pull_repo=pull_repo)


def test_issue_links_distinguish_blockers_dependents_and_mentions_across_pages() -> None:
    issue_url = "https://github.com/acme/app/issues/12"
    path = "/repos/acme/app/issues/12"
    first = {"html_url": "https://github.com/acme/lib/issues/3", "title": "Library release", "state": "open"}
    closed = {"html_url": "https://github.com/acme/lib/issues/5", "title": "Schema published", "state": "closed"}
    dependent = {"html_url": "https://github.com/acme/app/issues/7", "title": "Package installer", "state": "open"}
    mention = {"html_url": "https://github.com/acme/app/issues/11", "title": "User guide", "state": "open"}
    pull = {**mention, "html_url": "https://github.com/acme/app/pull/42", "pull_request": {}}
    api = FakeGitHub()
    api.answer(
        "GET",
        f"{path}/timeline?per_page=100",
        [{"event": "cross-referenced", "source": {"issue": item}} for item in (first, mention, pull, mention)],
    )
    page = f"{path}/dependencies/blocked_by?per_page=100&page=2"
    api.answer(
        "GET",
        f"{path}/dependencies/blocked_by?per_page=100",
        [first],
        headers={"Link": f'<https://api.github.com{page}>; rel="next"'},
    )
    api.answer("GET", page, [closed])
    api.answer("GET", f"{path}/dependencies/blocking?per_page=100", [dependent])
    with api.serving():
        links = GitHubCodeHost(token=TOKEN).list_issue_links(issue_url=issue_url)

    assert sorted((row["url"], row["link"], row["title"], row["state"]) for row in links) == sorted(
        (row["html_url"], relation, row["title"], row["state"])
        for row, relation in (
            (first, "is_blocked_by"),
            (closed, "is_blocked_by"),
            (dependent, "blocks"),
            (mention, "mentions"),
        )
    )


@pytest.mark.parametrize("direction", ["blocked_by", "blocking"])
def test_a_failed_dependency_read_cannot_make_an_issue_appear_unblocked(direction: str) -> None:
    api = FakeGitHub()
    path = "/repos/acme/app/issues/12"
    for endpoint in ("timeline", "dependencies/blocked_by", "dependencies/blocking"):
        api.answer("GET", f"{path}/{endpoint}?per_page=100", [])
    api.answer("GET", f"{path}/dependencies/{direction}?per_page=100", {"message": "Unavailable"}, status=403)
    with api.serving(), pytest.raises(CommandFailedError):
        GitHubCodeHost(token=TOKEN).list_issue_links(issue_url="https://github.com/acme/app/issues/12")


@pytest.mark.parametrize("payload", [{"issues": []}, [{"title": "Missing link and state"}]])
def test_an_unreadable_blocker_list_is_reported_as_an_incomplete_read(payload: object) -> None:
    api = FakeGitHub()
    path = "/repos/acme/app/issues/12"
    api.answer("GET", f"{path}/timeline?per_page=100", [])
    api.answer("GET", f"{path}/dependencies/blocking?per_page=100", [])
    api.answer("GET", f"{path}/dependencies/blocked_by?per_page=100", payload)
    with api.serving(), pytest.raises((TypeError, ValueError)):
        GitHubCodeHost(token=TOKEN).list_issue_links(issue_url="https://github.com/acme/app/issues/12")


@pytest.mark.parametrize(
    ("branch", "linked", "second_page", "expected"),
    [
        ("release", True, False, False),
        ("main", False, False, False),
        ("main", True, False, True),
        ("main", True, True, True),
    ],
)
def test_only_the_default_branch_closing_relation_confirms_the_issue(
    branch: str, *, linked: bool, second_page: bool, expected: bool
) -> None:
    issue_url = "https://github.com/acme/app/issues/12"
    url = "https://github.com/acme/app/pull/42"
    pull = {"html_url": url, "body": "Fixes #12", "state": "closed", "pull_request": {"merged_at": "today"}}
    api = FakeGitHub()
    api.answer(
        "GET",
        "/repos/acme/app/issues/12/timeline?per_page=100",
        [{"event": "cross-referenced", "source": {"issue": pull}}],
    )
    api.graphql = lambda _query, variables: {
        "data": {
            "repository": {
                "pullRequest": {
                    "baseRefName": branch,
                    "baseRepository": {"defaultBranchRef": {"name": "main"}},
                    "closingIssuesReferences": {
                        "nodes": [{"url": issue_url}]
                        if linked and (not second_page or variables.get("after") == "next")
                        else [],
                        "pageInfo": {"hasNextPage": second_page and not variables.get("after"), "endCursor": "next"},
                    },
                }
            }
        }
    }
    with api.serving():
        (row,) = GitHubCodeHost(token=TOKEN).list_issue_related_prs(issue_url=issue_url)
    assert row["closes"] is expected


def test_a_connected_timeline_event_can_identify_a_merged_closing_request() -> None:
    issue_url = "https://github.com/acme/app/issues/12"
    url = "https://github.com/acme/app/pull/42"
    api = FakeGitHub()
    api.answer("GET", "/repos/acme/app/issues/12/timeline?per_page=100", [{"event": "connected", "node_id": "event"}])

    def graphql(_query: str, variables: dict[str, object]) -> object:
        if variables.get("id") == "event":
            return {
                "data": {
                    "node": {
                        "source": {"url": url, "title": "Deliver the work", "state": "MERGED", "mergedAt": "today"},
                        "subject": {},
                    }
                }
            }
        return {
            "data": {
                "repository": {
                    "pullRequest": {
                        "baseRefName": "main",
                        "baseRepository": {"defaultBranchRef": {"name": "main"}},
                        "closingIssuesReferences": {
                            "nodes": [{"url": issue_url}],
                            "pageInfo": {"hasNextPage": False},
                        },
                    }
                }
            }
        }

    api.graphql = graphql
    with api.serving():
        (row,) = GitHubCodeHost(token=TOKEN).list_issue_related_prs(issue_url=issue_url)
    assert (row["url"], row["state"], row["closes"]) == (url, "merged", True)

"""Uncached, complete review activity for pristine admission, using in-memory wires."""

import httpx
import pytest

from teatree.backends.gitlab import GitLabCodeHost
from tests.teatree_backends._gitlab_wire import GitLabWire


def wire() -> GitLabWire:
    return GitLabWire(
        {
            "projects/org%2Frepo": {"id": 42, "path_with_namespace": "org/repo", "path": "repo"},
            "projects/42/merge_requests/5/notes": [{"author": {"username": "colleague"}, "body": "inline reply"}],
            "projects/42/merge_requests/5/approvals": {"approved_by": []},
        }
    )


def test_gitlab_includes_notes_and_live_approvals_without_the_approval_cache() -> None:
    client = wire()
    host = GitLabCodeHost(client=client)
    assert host.list_pr_review_activity(repo="org/repo", pr_iid=5) == [
        {"author": {"username": "colleague"}, "body": "inline reply"}
    ]
    client.routes["projects/42/merge_requests/5/approvals"] = {"approved_by": [{"user": {"username": "reviewer"}}]}
    assert host.list_pr_review_activity(repo="org/repo", pr_iid=5) == [
        {"author": {"username": "colleague"}, "body": "inline reply"},
        {"author": {"username": "reviewer"}, "state": "APPROVED"},
    ]
    assert client.paths.count("projects/42/merge_requests/5/approvals") == 2


def test_gitlab_marks_the_authors_its_user_record_calls_bots() -> None:
    client = wire()
    client.routes["projects/42/merge_requests/5/notes"] = [
        {"author": {"id": 7, "username": "assistant"}, "body": "a finding"},
        {"author": {"id": 8, "username": "colleague"}, "body": "a reply"},
    ]
    client.routes["users/7"] = {"id": 7, "bot": True}
    client.routes["users/8"] = {"id": 8, "bot": False}

    activity = GitLabCodeHost(client=client).list_pr_review_activity(repo="org/repo", pr_iid=5)

    assert [entry["author"].get("bot", False) for entry in activity] == [True, False]


@pytest.mark.parametrize("endpoint", ["notes", "approvals"])
def test_gitlab_activity_read_errors_raise(endpoint: str) -> None:
    client = wire()
    client.failures[f"projects/42/merge_requests/5/{endpoint}"] = 503
    with pytest.raises(httpx.HTTPStatusError):
        GitLabCodeHost(client=client).list_pr_review_activity(repo="org/repo", pr_iid=5)


@pytest.mark.parametrize(
    ("endpoint", "payload"),
    [("notes", {}), ("approvals", {}), ("approvals", {"approved_by": [None]})],
)
def test_gitlab_incomplete_activity_raises(endpoint: str, payload: object) -> None:
    client = wire()
    client.routes[f"projects/42/merge_requests/5/{endpoint}"] = payload
    with pytest.raises((ValueError, TypeError)):
        GitLabCodeHost(client=client).list_pr_review_activity(repo="org/repo", pr_iid=5)

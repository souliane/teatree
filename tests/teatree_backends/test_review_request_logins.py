"""Reviewers and assignees used to exempt an owner's direct requests."""

import pytest

from teatree.backends.gitlab import GitLabCodeHost
from tests.teatree_backends._gitlab_wire import GitLabWire


@pytest.mark.parametrize("field", ["reviewers", "assignees"])
def test_gitlab_reads_reviewers_and_assignees(field: str) -> None:
    wire = GitLabWire(
        {
            "projects/org%2Frepo": {"id": 42, "path_with_namespace": "org/repo", "path": "repo"},
            "projects/42/merge_requests/5": {"reviewers": [], "assignees": [], field: [{"username": "owner"}]},
        }
    )
    assert GitLabCodeHost(client=wire).get_pr_review_request_logins(
        pr_url="https://gitlab.example/org/repo/-/merge_requests/5"
    ) == ("owner",)


@pytest.mark.parametrize("payload", [{}, [], {"reviewers": [], "assignees": None}])
def test_an_unreadable_assignment_list_is_unknown(payload: object) -> None:
    wire = GitLabWire(
        {
            "projects/org%2Frepo": {"id": 42, "path_with_namespace": "org/repo", "path": "repo"},
            "projects/42/merge_requests/5": payload,
        }
    )
    assert (
        GitLabCodeHost(client=wire).get_pr_review_request_logins(
            pr_url="https://gitlab.example/org/repo/-/merge_requests/5"
        )
        is None
    )

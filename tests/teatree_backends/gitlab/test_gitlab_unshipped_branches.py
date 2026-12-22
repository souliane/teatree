"""Whether a GitLab branch still holds a change no merged request carried to the target."""

from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import pytest

from teatree.backends.gitlab.api import GitLabAPI
from teatree.backends.gitlab.client import GitLabCodeHost
from teatree.backends.gitlab.pr_reads import list_unshipped_branches


def _client(
    merge_requests_by_commit: dict[str, list[dict[str, object]]], commits: list[dict[str, object]]
) -> MagicMock:
    client = MagicMock()
    branch = {"name": "5346-work", "commit": {"id": "tip"}, "merged": False}
    client.get_json.return_value = {"commits": commits}
    client.get_json_paginated.side_effect = lambda endpoint, **_: (
        [branch]
        if "repository/branches" in endpoint
        else merge_requests_by_commit[endpoint.split("/commits/")[1].split("/")[0]]
    )
    return client


_SIBLING_SHIPPED = [{"id": sha, "parent_ids": ["p"]} for sha in ("c1", "c2", "c3")] + [
    {"id": "m1", "parent_ids": ["p", "q"]}
]


def test_a_branch_whose_commits_all_merged_through_a_sibling_request_is_shipped() -> None:
    merged = [{"iid": 161, "state": "merged"}]
    client = _client({"c1": merged, "c2": merged, "c3": merged}, _SIBLING_SHIPPED)
    project = SimpleNamespace(project_id=42, default_branch="main")

    assert list_unshipped_branches(client, project, repo="souliane/teatree", prefix="5346-") == []
    client.get_json.assert_called_once_with("projects/42/repository/compare?from=main&to=5346-work")


def test_a_commit_no_merged_request_carries_keeps_the_branch_unshipped() -> None:
    merged = [{"iid": 161, "state": "merged"}]
    client = _client({"c1": merged, "c2": [{"iid": 170, "state": "opened"}], "c3": merged}, _SIBLING_SHIPPED)
    project = SimpleNamespace(project_id=42, default_branch="main")

    assert list_unshipped_branches(client, project, repo="souliane/teatree", prefix="5346-") == ["5346-work"]


def test_merged_or_unrelated_branch_is_skipped_before_merge_request_read() -> None:
    client = MagicMock()
    client.get_json_paginated.return_value = [
        {"name": "5346-merged", "commit": {"id": "sha"}, "merged": True},
        {"name": "other-work", "commit": {"id": "sha"}, "merged": False},
    ]
    assert (
        list_unshipped_branches(client, SimpleNamespace(project_id=42), repo="souliane/teatree", prefix="5346-") == []
    )
    client.get_json_paginated.assert_called_once()


@pytest.mark.parametrize(
    ("commits", "requests", "message"),
    [
        (None, [], "invalid branch comparison"),
        ([{"id": "c1"}], [], "invalid branch comparison"),
        ([{"id": "c1", "parent_ids": ["p"]}], [{}], "invalid merge request"),
    ],
)
def test_a_malformed_forge_answer_is_unverified(commits: object, requests: list[object], message: str) -> None:
    client = _client({"c1": requests}, [])
    client.get_json.return_value = {"commits": commits}
    with pytest.raises(TypeError, match=message):
        list_unshipped_branches(
            client, SimpleNamespace(project_id=42, default_branch="main"), repo="souliane/teatree", prefix="5346-"
        )


def test_non_list_page_raises() -> None:
    client = GitLabAPI(token="x")
    response = MagicMock()
    response.json.return_value = {"message": "error"}
    with patch.object(client, "_get", return_value=response), pytest.raises(TypeError, match="non-list"):
        client.get_json_paginated("projects/42/repository/branches", require_list=True)


def test_http_500_raises_instead_of_reporting_no_branches() -> None:
    client = GitLabAPI(token="x")
    response = httpx.Response(500, request=httpx.Request("GET", "https://gitlab.com/api/v4/projects/42"))
    with patch.object(client, "_get", return_value=response), pytest.raises(httpx.HTTPStatusError):
        client.get_json_paginated("projects/42/repository/branches", require_list=True)


def test_host_preserves_local_qualified_and_bare_project_resolution() -> None:
    client = MagicMock()
    host = GitLabCodeHost(client=client)
    with patch("teatree.backends.gitlab.pr_reads.list_unshipped_branches", return_value=[]):
        with TemporaryDirectory() as directory:
            assert host.list_unshipped_branches(repo=directory, prefix="5346-") == []
            client.resolve_project_from_remote.assert_called_once_with(directory)
        client.reset_mock()
        assert host.list_unshipped_branches(repo="souliane/teatree", prefix="5346-") == []
        client.resolve_project.assert_called_once_with("souliane/teatree")
        client.reset_mock()
        assert host.list_unshipped_branches(repo="teatree", prefix="5346-") == []
        client.resolve_project_from_remote.assert_called_once_with(".")

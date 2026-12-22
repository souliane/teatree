"""Whether an account may push to a repository, as each forge answers it."""
# test-path: cross-cutting — one question asked of both forges.

from unittest.mock import MagicMock, patch

import pytest

from teatree.backends.github.client import GitHubCodeHost
from teatree.backends.gitlab.api import GitLabAPI, ProjectInfo
from teatree.backends.gitlab.project_access import may_write

PROJECT = ProjectInfo(project_id=7, path_with_namespace="acme/shop", short_name="shop")


@pytest.mark.parametrize(("permission", "may"), [("admin", True), ("write", True), ("read", False), ("none", False)])
def test_on_github_the_repositorys_own_permission_decides(permission: str, *, may: bool) -> None:
    with patch("teatree.backends.github.client.api_get", return_value={"permission": permission}) as read:
        assert GitHubCodeHost(token="t").may_write_repository(repo="acme/shop", login="amy") is may

    assert read.call_args.args == ("repos/acme/shop/collaborators/amy/permission",)


@pytest.mark.parametrize(("level", "may"), [(50, True), (30, True), (20, False), (None, False)])
def test_on_gitlab_a_developer_may_and_a_reporter_may_not(level: int | None, *, may: bool) -> None:
    client = MagicMock(spec=GitLabAPI)
    client.get_json_paginated.return_value = [
        {"username": "amy-two", "access_level": 50},
        {"username": "Amy", "access_level": level},
    ]

    assert may_write(client, PROJECT, "amy") is may


def test_nobody_named_may_not() -> None:
    assert not GitHubCodeHost(token="t").may_write_repository(repo="acme/shop", login="")
    assert not may_write(MagicMock(spec=GitLabAPI), PROJECT, "")

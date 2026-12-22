from unittest.mock import patch

import httpx
import pytest

from teatree.backends.gitlab import GitLabCodeHost
from teatree.forge_client import forge_merged_lookup as lookup
from tests._real_service_guard_kit import RealServiceRefusedError

TEST_TOKEN = "test-token"


def test_an_unavailable_backend_supplies_no_merge_proof() -> None:
    with (
        patch.object(lookup, "remote_url", return_value="https://gitlab.com/group/project.git"),
        patch.object(lookup.backend_factory, "code_host_for_repo_from_overlay", return_value=None),
    ):
        assert lookup.merged_request("repo", "branch") is None


def test_an_unresolved_project_supplies_no_merge_proof() -> None:
    def respond(_transport: httpx.HTTPTransport, _request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json=[])

    with (
        patch.object(lookup, "remote_url", return_value="https://gitlab.com/group/project.git"),
        patch.object(
            lookup.backend_factory, "code_host_for_repo_from_overlay", return_value=GitLabCodeHost(token=TEST_TOKEN)
        ),
        patch.object(httpx.HTTPTransport, "handle_request", respond),
    ):
        assert lookup.merged_request("repo", "branch") is None


def test_a_real_service_guard_refusal_remains_visible() -> None:
    with (
        patch.object(lookup, "remote_url", return_value="https://gitlab.com/group/project.git"),
        patch.object(
            lookup.backend_factory,
            "code_host_for_repo_from_overlay",
            side_effect=RealServiceRefusedError("guard refused"),
        ),
        pytest.raises(RealServiceRefusedError),
    ):
        lookup.merged_request("repo", "branch")

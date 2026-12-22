"""A GitLab read is judged by the project its path names, so a path the server resolves elsewhere is never sent."""

from unittest.mock import patch

import pytest

from teatree.backends.gitlab.http_client import GitLabHTTPClient
from teatree.core.backend_protocols import BackendResolutionError


@pytest.mark.parametrize(
    "endpoint",
    [
        "projects/acme%2Fshop/../../user",
        "projects/acme%2Fshop/%2e%2e/%2e%2e/user",
        "projects/acme%2Fshop/%252e%252e/x",
        "projects/acme%2Fshop//issues",
    ],
)
def test_a_read_with_a_dot_or_empty_segment_is_refused_before_it_is_sent(endpoint: str) -> None:
    client = GitLabHTTPClient(token="t")
    with (
        patch("teatree.backends.gitlab.http_client.client_for_url") as http,
        pytest.raises(BackendResolutionError, match="path segment"),
    ):
        client.get_json(endpoint)

    http.assert_not_called()

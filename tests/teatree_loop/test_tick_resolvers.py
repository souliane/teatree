"""A repository scope names each forge's web origin, so a GitHub pull request is inside the scope its overlay claims."""

from types import SimpleNamespace

import pytest

from teatree.backends.github import GitHubCodeHost
from teatree.backends.gitlab import GitLabCodeHost
from teatree.loop.tick_resolvers import _allowed_url_prefixes_for_host


@pytest.mark.parametrize(
    ("host", "prefix"),
    [
        (GitHubCodeHost(token="example-token"), "https://github.com/example-owner/example-repo/"),
        (
            GitLabCodeHost(token="example-token", base_url="https://gitlab.example/api/v4"),
            "https://gitlab.example/example-owner/example-repo/",
        ),
    ],
)
def test_each_forge_s_scope_is_built_on_its_own_web_origin(host: object, prefix: str) -> None:
    overlay = SimpleNamespace(get_workspace_repos=lambda: ["example-owner/example-repo"])
    backend = SimpleNamespace(name="example", overlay=overlay)

    assert _allowed_url_prefixes_for_host(backend, host) == (prefix,)

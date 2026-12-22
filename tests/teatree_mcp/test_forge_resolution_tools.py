from unittest.mock import Mock, patch

import pytest
from asgiref.sync import async_to_sync
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from teatree.backends.sentry import SentryClient
from teatree.backends.types import Service
from teatree.core.pr_message import PrMessage
from teatree.core.publishing.host import CodeHostPublishHost
from teatree.core.publishing.publish import PublishKind, PublishRefusedError
from teatree.mcp import services_forge, services_sentry
from tests._send_gate import allow_github_repos
from tests.teatree_core.publishing._recording_host import RecordingHost


def test_pr_update_validates_the_forge_before_publishing() -> None:
    server = MCPServer("test")
    services_forge.register_pr_update(server, Service.GITLAB)
    with pytest.raises(ToolError, match=r"GitLab|gitlab"):
        async_to_sync(server.call_tool)(
            "gitlab_pr_update", {"pr_url": "https://github.com/example/repo/pull/42", "title": "Title"}
        )


def test_sentry_tool_uses_the_checked_resolution() -> None:
    server = MCPServer("test")
    services_sentry.register_resolution(server)
    with (
        patch.object(services_sentry, "_client", return_value=SentryClient(org="example", token="example")),
        pytest.raises(ToolError, match="issue ID"),
    ):
        async_to_sync(server.call_tool)("sentry_issue_resolve", {"issue_id": "../"})


@pytest.mark.django_db(transaction=True)
class TestPublishedMergeRequest:
    def test_pr_update_publishes_the_checked_body(self, monkeypatch: pytest.MonkeyPatch) -> None:
        server = MCPServer("test")
        services_forge.register_pr_update(server, Service.GITHUB)
        host = RecordingHost()
        url = "https://github.com/example-owner/example-repo/pull/42"
        allow_github_repos("example-owner/example-repo")
        monkeypatch.setattr("teatree.core.gates.privacy_gate.target_is_public", lambda *_args, **_kwargs: False)
        with patch("teatree.core.management.commands.publish.build_publish_host", return_value=host):
            async_to_sync(server.call_tool)("github_pr_update", {"pr_url": url, "body": "Restores the missing value."})

        assert len(host.writes) == 1
        assert host.writes[0][1] == url
        assert "Restores the missing value." in host.live


@pytest.mark.parametrize("field", ["title", "body"])
def test_publish_host_checks_its_own_canonical_mr_url(field: str) -> None:
    public = "https://gitlab.com/example/repo/-/merge_requests/42"
    private = public.replace("gitlab.com", "git.example.invalid")
    backend = Mock()
    backend.update_pr_title = Mock(return_value={})
    backend.update_pr_body = Mock(return_value={})
    backend.fetch_pr_message.return_value = PrMessage("Title", "Body", private)
    kind = PublishKind.PR_TITLE if field == "title" else PublishKind.PR_BODY
    host = CodeHostPublishHost(backend)
    with pytest.raises(PublishRefusedError):
        host.write(kind, public, "New text")
    backend.update_pr_title.assert_not_called()
    backend.update_pr_body.assert_not_called()

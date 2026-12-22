"""Sentry MCP tools for issue triage.

Registered by :func:`teatree.mcp.server.build_server` only when a registered
overlay declares ``Service.SENTRY`` in ``required_third_party_services``. The
client is built through :func:`teatree.core.backend_factory.sentry_client_from_overlay`
(a core seam), never a direct ``teatree.backends.sentry`` import, so the
transport-boundary fitness test holds. Org and token come from the first
declaring overlay with a configured ``sentry_org`` (token via the
``sentry_token_pass_key`` secret registration).
"""

from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from asgiref.sync import sync_to_async
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from teatree.mcp.service_resolver import SENTRY
from teatree.types import RawAPIDict

if TYPE_CHECKING:
    from teatree.core.backend_registry import SentryReadClient

_READ_ONLY = ToolAnnotations(read_only_hint=True)


def _client() -> "SentryReadClient":
    return SENTRY.resolve()


async def _sentry_top_issues(project: str, *, limit: int = 10) -> list[dict[str, Any]]:
    """The most frequent unresolved Sentry issues for *project*, sorted by frequency."""
    return await sync_to_async(lambda: _client().get_top_issues(project=project, limit=limit), thread_sensitive=True)()


async def _sentry_issue_get(issue_id: str) -> dict[str, Any]:
    """One Sentry issue's summary (title, culprit, counts, status) by issue id."""
    return await sync_to_async(lambda: _client().get_issue(issue_id), thread_sensitive=True)()


async def _sentry_issue_events(issue_id: str, *, limit: int = 10) -> list[dict[str, Any]]:
    """Recent events for one Sentry issue — stack traces and context for triage."""
    return await sync_to_async(lambda: _client().get_issue_events(issue_id, limit=limit), thread_sensitive=True)()


async def _sentry_projects() -> list[dict[str, Any]]:
    """The declaring org's Sentry projects."""
    return await sync_to_async(lambda: _client().list_projects(), thread_sensitive=True)()


@runtime_checkable
class _ResolutionClient(Protocol):
    def resolve_issue(self, issue_id: str) -> RawAPIDict: ...


def register_resolution(server: MCPServer) -> None:
    async def resolve(issue_id: str) -> RawAPIDict:
        """Resolve one Sentry issue after its forge confirms the linked fix has merged."""

        def write() -> RawAPIDict:
            client = _client()
            if not isinstance(client, _ResolutionClient):
                msg = "The configured Sentry client does not support resolution"
                raise ToolError(msg)
            try:
                return client.resolve_issue(issue_id)
            except ValueError as exc:
                raise ToolError(str(exc)) from exc

        return await sync_to_async(write, thread_sensitive=True)()

    server.add_tool(resolve, name="sentry_issue_resolve", annotations=ToolAnnotations(read_only_hint=False))


def register(server: MCPServer) -> None:
    server.add_tool(_sentry_top_issues, name="sentry_top_issues", annotations=_READ_ONLY)
    server.add_tool(_sentry_issue_get, name="sentry_issue_get", annotations=_READ_ONLY)
    server.add_tool(_sentry_issue_events, name="sentry_issue_events", annotations=_READ_ONLY)
    server.add_tool(_sentry_projects, name="sentry_projects", annotations=_READ_ONLY)
    register_resolution(server)

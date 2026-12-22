"""The one declaring-overlay → configured-client resolver for the MCP service groups.

Every per-service tool group (forge / slack / notion / sentry / sharepoint) needs the
same thing: the first registered overlay that both declares the group's
:class:`~teatree.backends.types.Service` in ``required_third_party_services`` AND has a
configured client for it. :data:`SERVICE_CLIENTS` names, per service, the
``backend_factory`` builder that answers it per overlay — ``None`` when the overlay declares the
service but has no credentials — and what a missing client is called. The tool groups
and ``t3 doctor``'s declared-services check resolve through the same entries, so they
agree on what "configured" means.

A read whose scope belongs to one overlay (the forge's issue projects) walks every
declaring overlay and builds that overlay's own client inside its own failure boundary, so
a project is never asked through another overlay's account or host and one overlay's
failure never reaches another's.

Overlay discovery rides the ``lru_cache``-backed ``_discover_overlays`` and each
factory's own per-overlay cache, so a per-call resolve is a cache hit, not a
rebuild. Each service keeps a thin named ``_client`` / ``_forge_client`` wrapper
(the test patch seam) that delegates here.
"""

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from mcp.server.mcpserver.exceptions import ToolError

from teatree.backends.types import Service
from teatree.core.backend_factory import (
    configured_messaging_from_overlay,
    notion_client_from_overlay,
    sentry_client_from_overlay,
    sharepoint_client_from_overlay,
)
from teatree.core.forge_host_factory import github_code_host_from_overlay, gitlab_code_host_from_overlay
from teatree.core.overlay_loader import get_all_overlays
from teatree.utils.forge import FORGE_HOSTS

if TYPE_CHECKING:
    from teatree.core.overlay import OverlayBase


def declaring_overlay_entries(service: Service) -> Iterator[tuple[str, "OverlayBase"]]:
    for name, overlay in get_all_overlays().items():
        if service in overlay.config.required_third_party_services:
            yield name, overlay


def public_server(service: Service) -> str:
    return f"https://{FORGE_HOSTS[service.value]}"


def web_server(service: Service, overlay: "OverlayBase") -> str:
    """Where *overlay* reads *service*'s pages: a GitLab of its own where its ``gitlab_url`` names one."""
    if service is not Service.GITLAB or not overlay.config.gitlab_url:
        return public_server(service)
    api = urlsplit(overlay.config.gitlab_url)
    return f"{api.scheme}://{api.netloc}".casefold()


def no_configured_client_message(description: str) -> str:
    return f"No registered overlay declares a configured {description}"


def resolve_declaring_overlay_client[Client](
    service: Service,
    build: Callable[[str], Client | None],
    *,
    description: str,
) -> Client:
    """Return the first declaring overlay's configured client for *service*.

    Raises ``ToolError`` naming *description* when no registered overlay
    declares *service* with a configured client.
    """
    for name, _overlay in declaring_overlay_entries(service):
        client = build(name)
        if client is not None:
            return client
    raise ToolError(no_configured_client_message(description))


def declaring_overlays() -> dict[Service, list[str]]:
    declarers: dict[Service, list[str]] = {}
    for name, overlay in get_all_overlays().items():
        for service in overlay.config.required_third_party_services:
            declarers.setdefault(service, []).append(name)
    return declarers


@dataclass(frozen=True, slots=True)
class ServiceClient[Client]:
    service: Service
    build: Callable[[str], Client | None]
    description: str

    def resolve(self) -> Client:
        return resolve_declaring_overlay_client(self.service, self.build, description=self.description)

    def answering_server(self) -> str:
        """The web server the client :meth:`resolve` returns asks; the forge's public one while no client is there."""
        overlays = declaring_overlay_entries(self.service)
        answering = (web_server(self.service, overlay) for name, overlay in overlays if self.build(name) is not None)
        return next(answering, public_server(self.service))

    def read_servers(self) -> frozenset[str]:
        """Every web server a listing over all declaring overlays reads."""
        declared = (web_server(self.service, overlay) for _name, overlay in declaring_overlay_entries(self.service))
        return frozenset({self.answering_server(), *declared})


GITHUB = ServiceClient(Service.GITHUB, github_code_host_from_overlay, "github code host")
GITLAB = ServiceClient(Service.GITLAB, gitlab_code_host_from_overlay, "gitlab code host")
# The configured variant skips a noop-messaging overlay that declares Slack without credentials.
SLACK = ServiceClient(Service.SLACK, configured_messaging_from_overlay, "Slack messaging backend")
NOTION = ServiceClient(Service.NOTION, notion_client_from_overlay, "Notion client")
SENTRY = ServiceClient(Service.SENTRY, sentry_client_from_overlay, "Sentry org (sentry_org + sentry_token_pass_key)")
SHAREPOINT = ServiceClient(
    Service.SHAREPOINT,
    sharepoint_client_from_overlay,
    "SharePoint document library (FACTORY_SHAREPOINT_* environment)",
)
FORGE_CLIENTS = {GITHUB.service: GITHUB, GITLAB.service: GITLAB}
# `Any`: each value is a ServiceClient of a different client type, and the dataclass is invariant in it.
SERVICE_CLIENTS: dict[Service, ServiceClient[Any]] = {
    client.service: client for client in (GITHUB, GITLAB, SLACK, NOTION, SENTRY, SHAREPOINT)
}

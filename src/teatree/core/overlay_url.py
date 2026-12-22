"""Resolve an overlay instance from a forge URL.

The URL-context counterpart of the ticket/worktree/repo resolvers in
:mod:`teatree.core.overlay_loader`. Kept in its own module so the loader stays
under the module-health public-function cap; it is re-exported from
``overlay_loader`` for callers that import it alongside the sibling resolvers.
"""

from typing import TYPE_CHECKING

from django.core.exceptions import ImproperlyConfigured

if TYPE_CHECKING:
    from teatree.core.overlay import OverlayBase


def get_overlay_for_url(url: str) -> "OverlayBase":
    """Resolve the overlay that owns the forge ``url``; a URL no overlay owns resolves to the installed one.

    The URL-context counterpart of ``get_overlay_for_ticket`` / ``get_overlay_for_worktree``,
    for call sites that hold a forge issue/PR URL but no ticket/worktree row.
    """
    from teatree.core.overlay_loader import get_overlay, infer_overlay_for_url

    return get_overlay(infer_overlay_for_url(url) or None)


def on_configured_gitlab(url: str) -> bool:
    """Whether *url* is a plain https address on the GitLab server of the overlay that owns it."""
    from teatree.utils.forge_server import UntrustedForgeHostError, configured_server

    try:
        configured_server(url, get_overlay_for_url(url).config.gitlab_url)
    except (ImproperlyConfigured, StopIteration, UntrustedForgeHostError):
        return False
    return True

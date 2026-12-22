"""The one code host of a named forge for an overlay, or of a URL's own forge with the login picked for it.

It also answers which forge serves a repository and which of the overlay's hosts reads it: a link names its own host,
a bare ``owner/repo`` slug takes the forge the overlays' ``owned_repos`` declare for it
(:func:`~teatree.core.merge.host_kind.declared_scope_forge`), and a repository on the default host's forge, or on no
known forge, keeps the overlay's cached default host, as every reader did before a second forge.
"""

import logging
from collections.abc import Sequence

from django.core.exceptions import ImproperlyConfigured

from teatree.core import backend_factory
from teatree.core.backend_protocols import CodeHostBackend
from teatree.core.backend_registry import get_backend_provider
from teatree.core.intake.queue_order import ProjectBoard, project_board
from teatree.core.overlay_loader import get_all_overlays, get_overlay
from teatree.core.overlay_url import get_overlay_for_url
from teatree.utils.forge import forge_from_remote

logger = logging.getLogger(__name__)


def github_code_host_from_overlay(overlay_name: str) -> CodeHostBackend | None:
    config = get_overlay(overlay_name).config
    token = config.get_github_token()
    return get_backend_provider().build_github_host(token=token, board=project_board(config)) if token else None


def gitlab_code_host_from_overlay(overlay_name: str) -> CodeHostBackend | None:
    overlay = get_overlay(overlay_name)
    token = overlay.config.get_gitlab_token()
    return get_backend_provider().build_gitlab_host(token=token, base_url=overlay.config.gitlab_url) if token else None


def code_host_for_url(url: str, overlay_name: str = "") -> CodeHostBackend | None:
    """The host of *url*'s forge for reading, with the credential its owning overlay (or the one named) picks."""
    overlay = get_overlay(overlay_name) if overlay_name else get_overlay_for_url(url)
    return get_backend_provider().get_code_host_for_url(overlay, url)


def ladder_github_host(remote: str, action: str, *, board: ProjectBoard | None = None) -> CodeHostBackend | None:
    hook = next(filter(None, (registered.remote_token for registered in get_all_overlays().values())), None)
    token = hook(remote, "github", action) if hook is not None else ""
    return get_backend_provider().build_github_host(token=token, board=board) if token else None


def code_host_for_writing(url: str, overlay_name: str = "", *, action: str = "mr_write") -> CodeHostBackend | None:
    """The host that writes on *url*: the bot's, else on GitHub the login the identity ladder picks for *action* there.

    Only a write asks the ladder: its pick records a grant, which a read must not do on every tick.
    """
    overlay = get_overlay(overlay_name) if overlay_name else get_overlay_for_url(url)
    if forge_from_remote(url) != "github" or overlay.config.get_github_token():
        return get_backend_provider().get_code_host_for_url(overlay, url)
    return ladder_github_host(url, action)


def ref_forge(ref: str) -> str:
    """The forge serving *ref*, a link or a bare slug; ``""`` for none, and for a slug two forges are declared for."""
    from teatree.core.merge.errors import MergePreconditionError
    from teatree.core.merge.host_kind import declared_scope_forge

    if "://" in ref:
        return forge_from_remote(ref)
    try:
        return declared_scope_forge(ref)
    except MergePreconditionError:
        logger.warning("No forge is picked for %s: more than one is declared for it", ref, exc_info=True)
        return ""


def host_serving(ref: str, hosts: Sequence[CodeHostBackend]) -> CodeHostBackend | None:
    """Of an overlay's *hosts*, default first, the one serving *ref*: the default unless *ref* is on another forge."""
    forge = ref_forge(ref)
    if _default_serves(forge, hosts):
        return next(iter(hosts), None)
    return _on(forge, hosts)


def code_host_serving(ref: str, overlay_name: str = "") -> CodeHostBackend | None:
    """The overlay's cached default host, or its host on the other forge that serves *ref*."""
    default = backend_factory.code_host_from_overlay(overlay_name or None)
    if not (forge := ref_forge(ref)):
        return default
    try:
        hosts = get_backend_provider().get_code_hosts(get_overlay(overlay_name or None))
    except ImproperlyConfigured:
        return default
    return default if _default_serves(forge, hosts) else _on(forge, hosts)


def _default_serves(forge: str, hosts: Sequence[CodeHostBackend]) -> bool:
    """The first host, the overlay's default, serves an unknown forge, its own, and everything when none resolves."""
    return not forge or not hosts or hosts[0].forge == forge


def _on(forge: str, hosts: Sequence[CodeHostBackend]) -> CodeHostBackend | None:
    return next((host for host in hosts if host.forge == forge), None)

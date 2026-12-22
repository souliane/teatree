"""Registered overlay ownership for forge repositories and the installed core checkout.

Two surfaces need the same answer from different layers: the review surface derives a
post's forge base URL and API token from it
(:mod:`teatree.cli.review.forge_target`), and the publication privacy gate derives the
overlay whose rules attribute a public-target scan
(:mod:`teatree.core.gates.privacy_gate`). ``teatree.core`` cannot reach up into
``teatree.cli``, so the resolution lives here and the CLI delegates.

Resolution is by ENUMERATED repo identity first
(:func:`~teatree.core.overlay_loader.infer_overlay_for_url`, which matches each
overlay's ``get_workspace_repos()``), then by DECLARED forge namespace
(:func:`~teatree.core.overlays.overlay_namespace.namespace_owner`). Enumeration alone
leaves a repo created in a group an overlay owns but never added to its table resolving
to nothing — and on a multi-overlay install nothing means "ask the ambient overlay",
which has no claim on the target.
"""

import logging
from urllib.parse import urlparse

from teatree import paths
from teatree.config import discover_active_overlay
from teatree.core import overlay_loader
from teatree.core.overlay_loader import OverlayConfigResolver, infer_overlay_for_url
from teatree.core.overlays.overlay_namespace import namespace_owner
from teatree.core.overlays.review import RepoFixMode
from teatree.utils.git import remote_slug
from teatree.utils.overlay_pin import pinned_overlay_name
from teatree.utils.url_slug import slug_from_issue_or_pr_url

logger = logging.getLogger(__name__)


def owning_overlay_for_repo(repo: str, *, forge: str) -> str:
    """The overlay that owns *repo* on *forge*, or ``""`` when it is not exactly one.

    ``""`` for an unowned or ambiguously-owned slug, and for a registry whose declared
    scopes will not read — never a guess. A caller treats it as "resolve ambiently",
    which is what it had before asking.
    """
    if (scopes := _declared_scopes()) is None:
        return ""
    slug = repo.strip()
    return infer_overlay_for_url(slug) or namespace_owner(slug, scopes, forge=forge)


def _declared_scopes() -> list[tuple[str, dict[str, list[str]]]] | None:
    """``(overlay, owned_repos)`` for every registered overlay, or ``None`` when one will not read.

    An unreadable scope is not an absent one: dropping it can collapse a safe TIE
    into a single owner, and that owner then supplies the token and base URL the
    post is addressed with. So the whole attribution declines — the target reads
    as unowned — rather than the failed read silently picking a winner. Still never
    fatal: the failure is warned, not raised.
    """
    scopes: list[tuple[str, dict[str, list[str]]]] = []
    for name in OverlayConfigResolver.all_names():
        try:
            scopes.append((name, OverlayConfigResolver.owned_repos(name)))
        except Exception:
            logger.warning("Overlay %r owned_repos read failed while attributing a target repo", name, exc_info=True)
            return None
    return scopes


CORE_OVERLAY_NAME = "t3-teatree"


def checkout_owner_overlay() -> str | None:
    repo = str(paths.teatree_source_root())
    if not remote_slug(repo=repo):
        overlays = overlay_loader.get_all_overlays()
        return next(iter(overlays)) if len(overlays) == 1 else None
    return overlay_loader.overlay_name_of(overlay_loader.get_overlay_for_repo(repo)) or None


def core_owner_overlay() -> str | None:
    return overlay_loader.resolve_overlay_name(CORE_OVERLAY_NAME) or checkout_owner_overlay()


def running_overlay_name() -> str:
    names = overlay_loader.OverlayConfigResolver.all_names()
    if (pinned := pinned_overlay_name()) in names:
        return pinned
    active = discover_active_overlay()
    if active is not None and active.name in names:
        return active.name
    return names[0] if len(names) == 1 else ""


def repo_slug_of(ref: str) -> str:
    """The ``namespace/project`` a repo path, remote URL or issue/PR web URL names, or ``""``."""
    if "://" in ref and (slug := slug_from_issue_or_pr_url(urlparse(ref).path)):
        return slug
    return remote_slug(ref)


def resolve_repo_fix_mode(ref: str, *, overlay: str | None = None) -> RepoFixMode:
    """Whether the agent fixes rough edges it finds in *ref*'s repository, or only reports them."""
    return overlay_loader.get_overlay(overlay).repo_fix_mode(repo_slug_of(ref))

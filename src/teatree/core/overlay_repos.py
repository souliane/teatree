"""The full set of forge repos an overlay works in, and the projects whose issues it reads.

Issue intake, external outcomes and other overlay-wide consumers all use the full set.
Assigned-issue reads span the repos plus the issue trackers the overlay declares.
"""

from collections.abc import Iterable
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from django.core.exceptions import ImproperlyConfigured

from teatree.core.merge import normalize_repo_slug
from teatree.core.overlay_loader import get_overlay
from teatree.core.overlays.repo_ownership import repo_slug_of
from teatree.core.self_forge_identities import declared_identities_for_url
from teatree.utils.forge import forges_read
from teatree.utils.pr_ref import configured_forge_host

if TYPE_CHECKING:
    from teatree.core.models import Ticket
    from teatree.core.overlay import OverlayBase


def owned_repo_slugs(overlay: "OverlayBase | None") -> tuple[str, ...]:
    """The ``owner/name`` slugs of the repos this overlay works in.

    Unions the overlay's followup repos (where the factory files and picks up issues)
    with its declared merge-candidate working repos (e.g. an ``e2e`` companion), each
    normalized up to ``owner/repo``. An overlay with no repo declarations (or none at
    all) yields ``()`` — GitLab refuses a global issue search, so a GitLab scan over an empty
    scope reports an error.
    """
    if overlay is None:
        return ()
    return _unique_slugs((*overlay.merge_candidate_repo_slugs(), *overlay.get_followup_repos()))


type IntakeScope = tuple[tuple[str, ...], tuple[str, ...] | None]


def default_intake_scope(overlay: "OverlayBase | None", forge_url: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    return declared_identities_for_url(forge_url), issue_project_slugs(overlay)


def intake_assignee_scope(
    overlay: "OverlayBase | None", *, forge_url: str = "", fallback: IntakeScope | None = None
) -> IntakeScope:
    if overlay is not None and overlay.intake_assignee_scope is not None:
        return overlay.intake_assignee_scope()
    return fallback if fallback is not None else default_intake_scope(overlay, forge_url)


def watched_repositories(overlay_name: str) -> frozenset[str]:
    """The repositories the named overlay works in, case folded; none when this instance has no such overlay."""
    try:
        overlay = get_overlay(overlay_name)
    except ImproperlyConfigured:
        return frozenset()
    return frozenset(slug.casefold() for slug in owned_repo_slugs(overlay))


def issue_project_slugs(overlay: "OverlayBase | None") -> tuple[str, ...]:
    """The ``owner/name`` slugs of the projects whose issues this overlay reads.

    The owned repos plus the issue trackers the overlay declares through
    :meth:`~teatree.core.overlays.metadata.MetadataHooks.get_issue_tracker_projects`.
    """
    if overlay is None:
        return ()
    return _unique_slugs((*owned_repo_slugs(overlay), *overlay.get_issue_tracker_projects()))


def reads_issues_of(ticket: "Ticket") -> bool:
    """Whether *ticket*'s issue lives in a project its overlay reads issues from, on a forge that overlay reads."""
    try:
        overlay = get_overlay(ticket.overlay or None)
    except ImproperlyConfigured:
        return False
    issue_url = ticket.issue_url or ""
    read_hosts = {
        configured_forge_host(forge, overlay.config.gitlab_url) for forge in forges_read(overlay.config.code_host)
    }
    project = repo_slug_of(issue_url).casefold()
    return (
        bool(project)
        and (urlsplit(issue_url).hostname or "").casefold() in read_hosts
        and project in {slug.casefold() for slug in issue_project_slugs(overlay)}
    )


def _unique_slugs(values: Iterable[str]) -> tuple[str, ...]:
    slugs: list[str] = []
    seen: set[str] = set()
    for value in values:
        slug = normalize_repo_slug(value)
        if slug and slug.casefold() not in seen:
            slugs.append(slug)
            seen.add(slug.casefold())
    return tuple(slugs)

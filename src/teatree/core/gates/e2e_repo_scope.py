"""Which repositories the instance's mandatory-E2E gate covers: the one reader of its repository lists."""

from typing import TYPE_CHECKING
from urllib.parse import urlparse

from teatree.core.modelkit.gate_registry import register_resolver
from teatree.utils.git_remote import slug_from_remote
from teatree.utils.gitlab_project_path import declared_project_path
from teatree.utils.url_slug import slug_from_issue_or_pr_url

if TYPE_CHECKING:
    from teatree.core.models.ticket import Ticket
    from teatree.core.overlay import OverlayBase


def comparable_repo_slug(value: str) -> str:
    """The one form two repository slugs are compared in: normalized, without surrounding blanks or slashes, folded."""
    return declared_project_path(slug_from_remote(value.strip().strip("/")))


def _declared(paths: tuple[str, ...]) -> frozenset[str]:
    keys = frozenset(comparable_repo_slug(path) for path in paths)
    if "" in keys:
        msg = "the mandatory E2E scope names a repository without a project path"
        raise ValueError(msg)
    return keys


def _repo_lists(overlay: "OverlayBase") -> tuple[frozenset[str], frozenset[str]]:
    return _declared(overlay.mandatory_e2e_repo_slugs()), _declared(overlay.mandatory_e2e_exempt_repo_slugs())


def has_mandatory_e2e_scope(overlay: "OverlayBase") -> bool:
    covered, _exempt = _repo_lists(overlay)
    return bool(covered)


def _membership(slug: str, covered: frozenset[str], exempt: frozenset[str]) -> bool | None:
    """True for covered, False for outside, None for a repository requiring per-path classification."""
    key = comparable_repo_slug(slug)
    if not key:
        return None
    if key in exempt:
        return False
    return key in covered if covered else None


def covers_repo(overlay: "OverlayBase", slug: str) -> bool:
    return _membership(slug, *_repo_lists(overlay)) is True


def repos_outside_mandatory_e2e(overlay: "OverlayBase", slugs: tuple[str, ...]) -> bool:
    covered, exempt = _repo_lists(overlay)
    return bool(slugs) and all(_membership(slug, covered, exempt) is False for slug in slugs)


def slug_outside_mandatory_e2e(overlay: "OverlayBase", slug: str) -> bool:
    return repos_outside_mandatory_e2e(overlay, (slug,))


def repo_outside_mandatory_e2e(overlay: "OverlayBase", ticket: "Ticket", repo_slug: str = "") -> bool:
    """Whether *overlay* leaves the repository outside mandatory E2E.

    *repo_slug*, the merge request's own repository, is judged when given. Without it the overlay judges the ticket's
    repositories, or else the repository of ``ticket.issue_url``; an unparsable or absent URL names none, which keeps
    the per-path classifier.
    """
    if not repo_slug and (exempt_by_worktree_repos := overlay.ticket_repo_exempt_from_mandatory_e2e) is not None:
        return exempt_by_worktree_repos(overlay, ticket)
    slug = repo_slug or slug_from_issue_or_pr_url(urlparse(ticket.issue_url or "").path)
    return slug_outside_mandatory_e2e(overlay, slug)


register_resolver("mandatory_e2e_repo_outside", repo_outside_mandatory_e2e)

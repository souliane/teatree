from typing import TYPE_CHECKING
from urllib.parse import urlparse

from teatree.core.gates.e2e_repo_scope import comparable_repo_slug, repos_outside_mandatory_e2e
from teatree.core.modelkit.project_repo_identity import ProjectRepoIdentity
from teatree.seam_default.repos import declared_repos
from teatree.utils.url_slug import slug_from_issue_or_pr_url

if TYPE_CHECKING:
    from teatree.core.models import Ticket
    from teatree.core.overlay import OverlayBase


def ticket_repo_slugs(ticket: "Ticket") -> tuple[str, ...]:
    """Each relevant repository, retaining an empty entry for every unresolved worktree identity."""
    url_slug = _issue_url_slug(ticket)
    identity = ProjectRepoIdentity(declared_repos().project_path_by_name)
    worktrees = (identity.declared_project(repo) for repo in _worktree_paths(ticket))
    return tuple(dict.fromkeys((*([url_slug] if url_slug else []), *worktrees)))


def ticket_is_confined_to(ticket: "Ticket", slug: str) -> bool:
    """Whether every repo the ticket names, an unknown worktree repo included, is *slug*."""
    named, key = ticket_repo_slugs(ticket), comparable_repo_slug(slug)
    return bool(named and key) and all(comparable_repo_slug(repo) == key for repo in named)


def _issue_url_slug(ticket: "Ticket") -> str:
    return slug_from_issue_or_pr_url(urlparse(ticket.issue_url or "").path)


def _worktree_paths(ticket: "Ticket") -> tuple[str, ...]:
    if ticket.pk is None:
        return ()
    return tuple(sorted(set(ticket.worktrees.values_list("repo_path", flat=True))))


def project_path_of(repo_path: str) -> str:
    return ProjectRepoIdentity(declared_repos().project_path_by_name).declared_project(repo_path)


def repo_is_exempt_from_mandatory_e2e(overlay: "OverlayBase", ticket: "Ticket") -> bool:
    return repos_outside_mandatory_e2e(overlay, ticket_repo_slugs(ticket))

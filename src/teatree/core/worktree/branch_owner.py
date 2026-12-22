"""The one branch -> ticket answer for a PR a worktree produced."""

import logging
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from django.core.exceptions import ImproperlyConfigured
from django.db.models import Q

from teatree.core.forge_url import PlaceholderRow, is_synthetic_ticket_url
from teatree.core.intake.repo_scope import RepoIdentity, identity_from_host_and_slug
from teatree.core.modelkit.project_repo_identity import branch_for_repository, project_repo_identity_for_ticket
from teatree.core.models import Ticket, Worktree
from teatree.core.models.ticket_status import pr_open_hold
from teatree.core.overlay_loader import get_overlay_for_ticket
from teatree.hooks.remote_address import network_address
from teatree.utils.git_remote_ops import remote_url
from teatree.utils.git_run import run_with_status
from teatree.utils.url_slug import slug_from_issue_or_pr_url

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class BranchOwnership:
    ticket: Ticket | None = None
    unresolved: bool = False
    claimants: tuple[Ticket, ...] = ()

    @classmethod
    def resolve(cls, branch: str, *, repository: RepoIdentity) -> "BranchOwnership":
        if not branch:
            return cls()
        claims: dict[int, Ticket] = {}
        confirmed = bool(repository.host)
        for row, origin in _worktree_claims(branch):
            if repository.host and not _may_claim(origin, repository):
                continue
            claims[row.ticket_id] = row.ticket
            confirmed = confirmed and bool(origin.host)
        claimants = tuple(claims.values())
        if claimants and (not confirmed or len(claimants) > 1):
            return cls(unresolved=True, claimants=claimants)
        return cls(ticket=next(iter(claimants), None), claimants=claimants)

    @property
    def accountable(self) -> Ticket | None:
        """The one ticket holding the branch, confirmed or not; ``None`` when none or several do."""
        return self.claimants[0] if len(self.claimants) == 1 else None

    @property
    def opening_wait(self) -> str:
        """What a new merge request of the branch waits for, or ``""`` when it may open."""
        if self.unresolved:
            return "its branch owner to be confirmed"
        return pr_open_hold(self.ticket) if self.ticket is not None else ""


def ticket_owning_pr_branch(branch: str, *, repository: RepoIdentity) -> Ticket | None:
    """The one confirmed live author ticket for the repository and branch."""
    return BranchOwnership.resolve(branch, repository=repository).ticket


def tickets_on_branch(branch: str, *, repository: RepoIdentity) -> set[int]:
    """The tickets holding this branch, including claims whose repository cannot be resolved."""
    if not branch or not repository.host:
        return set()
    recorded = Ticket.objects.filter(
        Q(extra__branch=branch) | Q(extra__has_key="branches"),
        role=Ticket.Role.AUTHOR,
    ).exclude(state__in=Ticket.finished_states())
    checked: defaultdict[int, set[str]] = defaultdict(set)
    claimed = set()
    for row, origin in _worktree_claims(branch):
        if _may_claim(origin, repository):
            claimed.add(row.ticket_id)
        else:
            checked[row.ticket_id].update((row.repo_path.casefold(), origin.namespace))
    return claimed | {
        ticket.pk
        for ticket in recorded
        if ticket.pk not in claimed
        and _records_branch(ticket, branch=branch, repository=repository, checked=checked[ticket.pk])
    }


def _may_claim(origin: RepoIdentity, repository: RepoIdentity) -> bool:
    return origin == repository or (not origin.host and origin.namespace in {"", repository.namespace})


def _records_branch(ticket: Ticket, *, branch: str, repository: RepoIdentity, checked: set[str]) -> bool:
    from teatree.utils.git_guard import is_remote_project_path

    names = [name for name in ticket.repos or ("",) if branch_for_repository(ticket.extra or {}, name) == branch]
    if not names:
        return False
    try:
        identity = project_repo_identity_for_ticket(ticket)
    except Exception:
        logger.warning("Could not resolve the repositories of ticket %s", ticket.pk, exc_info=True)
        return True
    for name in names:
        path = identity.canonical(name)
        if {name.casefold(), path.casefold()} & checked:
            continue
        if not is_remote_project_path(path):
            return True
        if path.casefold() == repository.namespace:
            declared = _recorded_repository(ticket, name, path)
            if not declared.host or declared == repository:
                return True
    return False


def _recorded_repository(ticket: Ticket, name: str, slug: str) -> RepoIdentity:
    issue_slug = slug_from_issue_or_pr_url(urlsplit(ticket.issue_url).path)
    if issue_slug.casefold() == slug.casefold():
        issue = network_address(ticket.issue_url)
        return identity_from_host_and_slug(issue.host if issue else "", slug)
    try:
        declared = RepoIdentity.from_remote(get_overlay_for_ticket(ticket).repo_clone_url(name))
    except (ImproperlyConfigured, OSError):
        declared = RepoIdentity("", "")
    return declared if declared.namespace == slug.casefold() else RepoIdentity("", slug.casefold())


def _worktree_claims(branch: str) -> Iterator[tuple[Worktree, RepoIdentity]]:
    rows = (
        Worktree.objects.filter(branch=branch, ticket__role=Ticket.Role.AUTHOR)
        .exclude(ticket__state__in=Ticket.finished_states())
        .select_related("ticket")
    )
    for row in rows:
        issue_url = row.ticket.issue_url
        if is_synthetic_ticket_url(issue_url) or (
            PlaceholderRow.holds(issue_url) and issue_url != PlaceholderRow.url(branch)
        ):
            continue
        yield row, _worktree_repository(row)


def _worktree_repository(row: Worktree) -> RepoIdentity:
    from teatree.utils.git_guard import is_remote_project_path

    slug = row.repo_path if is_remote_project_path(row.repo_path) else ""
    checkout = row.worktree_path or str((row.extra or {}).get("clone_path", ""))
    if not checkout and Path(row.repo_path).is_absolute():
        checkout = row.repo_path
    if checkout:
        try:
            origin = RepoIdentity.from_remote(remote_url(checkout))
        except OSError:
            origin = RepoIdentity("", "")
        return origin if origin.host else RepoIdentity("", slug.casefold())
    if slug:
        return _recorded_repository(row.ticket, slug, slug)
    return RepoIdentity("", "")


def worktree_repo_slug(row: Worktree, *, timeout: float | None = None) -> str:
    """``repo_path`` is a slug or the clone directory's arbitrary leaf, so the leaf is read from origin."""
    from teatree.utils.git_guard import is_remote_project_path

    if is_remote_project_path(row.repo_path):
        return row.repo_path
    if not row.worktree_path:
        return ""
    if timeout is None:
        origin = remote_url(row.worktree_path)
    else:
        result = run_with_status(repo=row.worktree_path, args=["remote", "get-url", "origin"], timeout=timeout)
        if result.returncode:
            message = f"git remote get-url failed with status {result.returncode}"
            raise OSError(message)
        origin = result.stdout.strip()
    address = network_address(origin)
    return address.path if address else ""

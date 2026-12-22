"""Which repositories a ticket works on: the ones its agent named, recorded on the ticket.

The project an issue is filed in is where the ticket lives; it says nothing about where the code is.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, cast

from django.core.exceptions import ImproperlyConfigured
from django.db import transaction
from django.utils import timezone

from teatree.core.modelkit.project_repo_identity import ProjectRepoIdentity, project_repo_identity_for_ticket
from teatree.core.models import Ticket
from teatree.core.models.repo_expansion import RepoExpansion
from teatree.core.overlay_loader import get_overlay_for_ticket
from teatree.core.overlay_ownership import bare_name_owns, full_slug_owns
from teatree.core.worktree.worktree_roots import CheckoutState, probe_checkout
from teatree.utils.forge import forge_from_remote

if TYPE_CHECKING:
    from teatree.core.models.types import TicketExtra
    from teatree.core.overlay import OverlayBase

MADE_BY_ITS_RUN = "its run made a checkout of it"
NAMED_BY_THE_PLAN = "named by the plan"


class Claim(StrEnum):
    """Whose checkout one named for an issue number is, among the tickets carrying that number."""

    OWN = "own"
    RIVAL = "rival"
    CONTESTED = "contested"


def recorded_repo_names(ticket: Ticket) -> tuple[str, ...]:
    return tuple(name.strip() for name in ticket.repos or [] if isinstance(name, str) and name.strip())


def _stored_as_recorded(ticket: Ticket, names: list[str]) -> bool:
    return list(ticket.repos or []) == names


@dataclass(frozen=True, slots=True)
class TicketRepos:
    names: tuple[str, ...]
    provisioned: tuple[str, ...]
    branches: frozenset[str]
    identity: ProjectRepoIdentity

    @classmethod
    def of(cls, ticket: Ticket) -> "TicketRepos":
        extra = ticket.extra if isinstance(ticket.extra, dict) else {}
        rows = list(ticket.worktrees.order_by("pk")) if ticket.pk else []
        split = extra.get("branches")
        branches = {str(extra.get("branch") or ""), *(row.branch for row in rows)}
        branches.update(str(branch) for branch in (split.values() if isinstance(split, dict) else ()))
        return cls(
            names=recorded_repo_names(ticket),
            provisioned=tuple(row.repo_path for row in rows if row.repo_path),
            branches=frozenset(branches - {""}),
            identity=project_repo_identity_for_ticket(ticket),
        )

    @property
    def decided(self) -> bool:
        return bool(self.names)

    @property
    def projects(self) -> tuple[str, ...]:
        """The forge project of each named or provisioned repository that names or declares one."""
        paths = (self.identity.canonical(name) for name in (*self.names, *self.provisioned))
        return tuple(dict.fromkeys(path for path in paths if "/" in path))

    def includes(self, repo: str) -> bool:
        """Whether *repo*, a declared name or a forge project path, is one the ticket works on."""
        asked = self.identity.canonical(repo)
        return any(
            full_slug_owns(known, asked) or bare_name_owns(known, asked) or bare_name_owns(asked, known)
            for known in map(self.identity.canonical, (*self.names, *self.provisioned))
        )

    def claims(self, *, repo: str, branch: str) -> bool:
        return (bool(branch) and branch in self.branches) or self.includes(repo)


def requested_repo_names(overlay: "OverlayBase", issue_url: str, repos: str) -> list[str]:
    """The repositories a ``workspace ticket`` call names: its ``--repos``, else what the overlay hints for the issue.

    A ``--repos`` token may carry its own branch as ``repo:branch``; the name is the part before the first ``:``.
    """
    if repos:
        return [token.strip().split(":", 1)[0].strip() for token in repos.split(",") if token.strip()]
    return list(dict.fromkeys(name.strip() for name in overlay.get_issue_repos(issue_url) if name.strip()))


def undeclared_repos(ticket: Ticket, names: Iterable[object]) -> list[str]:
    """The *names* that are not a repository the ticket's overlay declares; every name when no overlay resolves."""
    named = [str(name) for name in names]
    try:
        overlay = get_overlay_for_ticket(ticket)
    except ImproperlyConfigured:
        return named
    identity = ProjectRepoIdentity(overlay.repo_project_paths())
    declared = {identity.canonical(name) for name in overlay.get_workspace_repos()}
    return [name for name in named if not name.strip() or identity.canonical(name) not in declared]


def plan_must_name_repos(ticket: Ticket) -> bool:
    # A conversation's anchor is a forge-shaped URL, yet nothing is ever built on a conversation.
    return (
        not recorded_repo_names(ticket) and not ticket.is_conversation() and bool(forge_from_remote(ticket.issue_url))
    )


def _new_names(ticket: Ticket, repos: Iterable[str]) -> list[str]:
    identity = project_repo_identity_for_ticket(ticket)
    known = {identity.canonical(name) for name in recorded_repo_names(ticket)}
    return [name for name in identity.distinct(repos) if identity.canonical(name) not in known]


def add_repos(ticket: Ticket, repos: Iterable[str], *, reason: str = "") -> list[str]:
    """Add *repos* to *ticket* in memory and return the new names; the caller holds the lock and saves."""
    prior = recorded_repo_names(ticket)
    added = _new_names(ticket, repos)
    ticket.repos = [*prior, *added]
    if prior and added:
        extra = cast("TicketExtra", ticket.extra if isinstance(ticket.extra, dict) else {})
        extra["repo_expansions"] = [*extra.get("repo_expansions", []), {"repos": added, "reason": reason.strip()}]
        ticket.extra = extra
    return added


def _expansion(added: list[str], reason: str, by: str) -> RepoExpansion:
    entry: RepoExpansion = {"repos": added, "reason": reason.strip()}
    if by:
        entry["by"] = by
        entry["at"] = timezone.now().isoformat()
    return entry


def record_ticket_repos(ticket: Ticket, repos: Iterable[str], *, reason: str = "", by: str = "") -> list[str]:
    """Record that *ticket* works on *repos*, under its lock, and return the names that were new.

    A caller that names itself in *by* gets an audited entry in ``repo_expansions`` even for the ticket's first names.
    """
    with transaction.atomic():
        locked = Ticket.objects.select_for_update().get(pk=ticket.pk)
        prior = recorded_repo_names(locked)
        added = _new_names(locked, repos)
        recorded = [*prior, *added]
        rewrites = not _stored_as_recorded(locked, recorded)
        if rewrites:
            locked.merge_extra(
                also_set={"repos": recorded},
                append_to_lists={"repo_expansions": [_expansion(added, reason, by)]}
                if added and (prior or by)
                else None,
            )
    if rewrites:
        ticket.repos = recorded
    return added


def repos_without_live_checkout(ticket: Ticket) -> list[str]:
    """The names *ticket* works on with no checkout a probe proves live: no row, or a row whose directory is gone."""
    repos = TicketRepos.of(ticket)
    live = {
        repos.identity.canonical(row.repo_path)
        for row in ticket.worktrees.all()
        if row.worktree_path and probe_checkout(Path(row.worktree_path)) is CheckoutState.CHECKOUT
    }
    return [name for name in repos.names if repos.identity.canonical(name) not in live]


def checkout_claim(ticket: Ticket, *, repo: str, branch: str) -> Claim:
    """Whose checkout of *repo* on *branch*, named for *ticket*'s number, is: the repository and branch decide."""
    mine = TicketRepos.of(ticket).claims(repo=repo, branch=branch)
    rivals = (
        list(Ticket.objects.filter(issue_number=ticket.issue_number, overlay=ticket.overlay).exclude(pk=ticket.pk))
        if ticket.pk and ticket.issue_number
        else []
    )
    theirs = any(TicketRepos.of(rival).claims(repo=repo, branch=branch) for rival in rivals)
    if mine != theirs:
        return Claim.OWN if mine else Claim.RIVAL
    if mine or any(not rival.is_settled for rival in rivals):
        return Claim.CONTESTED
    return Claim.OWN

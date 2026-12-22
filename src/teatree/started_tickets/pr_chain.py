"""Adopt an orphan on-disk worktree into a terminal Ticket row.

When a ticket has already shipped one MR (state in PR_OPENED / REVIEW_REQUESTED /
MERGED / RETRO_RECORDED / DELIVERED) and a new branch + on-disk worktree
exists for the next MR in the chain, ``t3 teatree pr create`` rejects with
``ticket has no worktree`` because the prior worktree row is gone and the
new on-disk worktree was never linked to the Ticket. This module turns
that orphan worktree into a ``Worktree`` row attached to the existing
terminal ticket so the multi-MR chain can keep flowing through the
overlay-managed PR-create path.

The ``Ticket.issue_url`` UniqueConstraint forbids cloning the row, so the
fix is row-attachment rather than row-cloning: the chain stays anchored
on one ticket pk and ``resolve_ship_worktree`` picks the
adopted row from the invoking PATH recorded on
``extra['ship_invoking_path']``, with its branch as the fallback.
"""

from pathlib import Path
from typing import ClassVar, NamedTuple

from teatree.core.models import Ticket, Worktree


class AdoptionResult(NamedTuple):
    """Outcome of an adoption attempt — what the management command prints."""

    adopted: bool
    reason: str
    worktree_id: int | None


class WorktreeAdopter:
    """Attach an orphan on-disk worktree to a terminal Ticket for a chain MR."""

    TERMINAL_STATES: ClassVar[frozenset[str]] = frozenset(
        {
            Ticket.State.PR_OPENED,
            Ticket.State.REVIEW_REQUESTED,
            Ticket.State.MERGED,
            Ticket.State.RETRO_RECORDED,
            Ticket.State.DELIVERED,
        },
    )

    def __init__(self, ticket: Ticket, branch: str, repo_path: str, worktree_path: Path) -> None:
        self.ticket = ticket
        self.branch = branch
        self.repo_path = repo_path
        self.worktree_path = worktree_path

    def adopt(self) -> AdoptionResult:
        if self.ticket.state not in self.TERMINAL_STATES:
            return AdoptionResult(
                adopted=False, reason=f"ticket state {self.ticket.state!r} is not terminal", worktree_id=None
            )
        if not self.worktree_path.is_dir():
            return AdoptionResult(
                adopted=False, reason=f"worktree path {self.worktree_path} does not exist on disk", worktree_id=None
            )
        existing = Worktree.objects.filter(ticket=self.ticket, repo_path=self.repo_path, branch=self.branch).first()
        if existing is not None:
            return AdoptionResult(
                adopted=False, reason=f"worktree row {existing.pk} already attached", worktree_id=existing.pk
            )
        worktree = Worktree.objects.create(
            ticket=self.ticket,
            overlay=self.ticket.overlay,
            repo_path=self.repo_path,
            branch=self.branch,
            extra={"worktree_path": str(self.worktree_path)},
        )
        self.ticket.merge_extra(
            set_keys={"ship_invoking_branch": self.branch, "ship_invoking_path": str(self.worktree_path)},
        )
        return AdoptionResult(
            adopted=True,
            reason=f"attached worktree row {worktree.pk} to ticket {self.ticket.pk}",
            worktree_id=worktree.pk,
        )

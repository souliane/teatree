"""Adopt a checkout under the ticket its branch names, and reopen a shipped ticket for a follow-up pull request."""

from pathlib import Path

from django.db import transaction

from teatree.core.intake.auto_ticket import synthetic_branch_ticket
from teatree.core.models import Ticket
from teatree.core.provision.worktree_adopt import WorktreeAdoptError, adopt_worktree_for_ticket, path_owner_for
from teatree.utils import git
from teatree.utils.git_forge import ForgeGit

# The terminal states a follow-up adoption must reopen to reach a shippable FSM
# state. Only MERGED/DELIVERED need the dedicated edge: PR_OPENED is already a
# legal ``ship()`` source and REVIEW_REQUESTED/RETRO_RECORDED are legal
# ``reconcile_reviewed`` sources (the shipping gate walks them to SELF_REVIEWED).
# IGNORED (abandoned) is deliberately absent — an abandoned ticket is not
# reopened for a new PR.
_FOLLOWUP_REOPEN_STATES: frozenset[str] = frozenset(
    {Ticket.State.MERGED, Ticket.State.DELIVERED},
)


@transaction.atomic
def adopt_branch_ticket(
    path: Path, branch: str, *, repo_name: str, overlay_name: str, forge: ForgeGit | None = None
) -> Ticket:
    if git.current_branch(repo=str(path)) != branch:
        msg = f"{path} is not standing on {branch!r}"
        raise WorktreeAdoptError(msg)
    ticket = synthetic_branch_ticket(branch, repo_name=repo_name, overlay_name=overlay_name)
    ticket = Ticket.objects.select_for_update().get(pk=ticket.pk)
    existing = path_owner_for(path)
    if existing is None:
        adopt_worktree_for_ticket(ticket, cwd=str(path), repo_name=repo_name, forge=forge)
    elif (existing.ticket_id, existing.branch, existing.repo_path) != (ticket.pk, branch, repo_name):
        msg = "A different ticket or repository already records this checkout."
        raise WorktreeAdoptError(msg)
    return ticket


def reopen_ticket_for_followup(ticket: Ticket) -> None:
    """Reopen a terminally-shipped *ticket* to SELF_REVIEWED so a follow-up ``ship()`` is legal.

    A no-op unless the ticket sits in a state with no path back to a shippable
    one (:data:`_FOLLOWUP_REOPEN_STATES` — MERGED/DELIVERED). Fired by
    ``pr create --adopt-worktree`` AFTER the hollow-ship guard passes, so
    the merged-branch refusal — not this edge — is what forecloses re-shipping
    already-merged work; this only unblocks a fresh branch with real commits.
    """
    if ticket.state in _FOLLOWUP_REOPEN_STATES:
        ticket.reopen_for_followup()
        ticket.save()

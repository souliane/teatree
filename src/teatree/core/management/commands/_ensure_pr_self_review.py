"""The ensure-pr path's self-review step: which checkout the pushed branch is, and whether its tip is reviewed."""

import logging
from pathlib import Path

from teatree.core.intake.resolve import _overlay_name_for_cwd
from teatree.core.models import Ticket
from teatree.core.provision.followup_adopt import adopt_branch_ticket
from teatree.core.review.pushed_head_look import review_owed_at
from teatree.core.worktree.branch_owner import worktree_repo_slug
from teatree.utils import git
from teatree.utils.git_worktree_query import repo_name_for_checkout

logger = logging.getLogger(__name__)


def checkout_repo(ticket: Ticket, branch_name: str, repo_slug: str) -> str:
    """The repo name of *ticket*'s checkout on *branch_name* in *repo_slug*, or ``""`` when none is recorded."""
    return next(
        (
            row.repo_path
            for row in ticket.worktrees.filter(branch=branch_name).order_by("pk")
            if worktree_repo_slug(row).casefold() == repo_slug.casefold()
        ),
        "",
    )


def branch_tip(repo_path: str, branch_name: str) -> str:
    return git.run(repo=repo_path, args=["rev-parse", "--verify", "--quiet", f"refs/heads/{branch_name}^{{commit}}"])


def adopt_ticketless_branch(repo_path: str, branch_name: str) -> Ticket | None:
    """Put the checkout of a branch no ticket owns on its own ``auto:`` ticket, where its self-review is queued.

    ``None`` when the checkout cannot carry a ticket (a main clone, another branch checked out, a path
    another ticket records): its MR stays open without a review, and the record says so.
    """
    try:
        checkout = Path(repo_path).resolve()
        return adopt_branch_ticket(
            checkout,
            branch_name,
            repo_name=repo_name_for_checkout(checkout),
            overlay_name=_overlay_name_for_cwd(checkout) or "",
        )
    except Exception:
        # Runs in the pre-push hook after the MR opened, so it never raises: the record is all that is left.
        logger.exception("The MR of %s is open with no self-review queued", branch_name)
        return None


def owed_self_review(ticket: Ticket, repo_path: str, branch_name: str, repo_slug: str) -> str:
    """Why the MR of *branch_name* may not open yet, read for this repo's own tip; ``""`` once it is reviewed.

    A push before the ticket is self-reviewed lands mid-delivery, where the ticket's own review follows,
    so nothing is queued. From ``self_reviewed`` on no other review of this repo's tip is coming:
    the (bounded) review is queued here, and the owed MR opens once it returns merge_safe.
    """
    return review_owed_at(
        ticket, branch_tip(repo_path, branch_name), repo=checkout_repo(ticket, branch_name, repo_slug)
    )

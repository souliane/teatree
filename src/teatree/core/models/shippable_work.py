"""Whether a ticket's checkout holds work to ship, which checkout ships, and the bearings that name it."""

from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING

from teatree.core.models.ticket_checkouts import ticket_worktrees
from teatree.core.models.ticket_worktree_checks import (
    WorktreeProbeUnverifiableError,
    dispatch_worktree,
    worktree_has_commits_ahead,
)
from teatree.utils import git
from teatree.utils.default_branches import NON_FEATURE_BRANCHES
from teatree.utils.run import CommandFailedError

if TYPE_CHECKING:
    from teatree.core.models.ticket import Ticket
    from teatree.core.models.worktree import Worktree


class ShippableWork(StrEnum):
    NONE = "none"
    COMMITS = "commits ahead of its base"
    UNCOMMITTED = "changes to tracked files that are not committed"


def shippable_work_of(worktree: "Worktree") -> ShippableWork:
    """Untracked files alone are scratch; a present checkout that cannot be read raises instead of reading as empty."""
    if worktree_has_commits_ahead(worktree):
        return ShippableWork.COMMITS
    path = worktree.checkout_path
    if not path or not worktree.branch or not Path(path).is_dir():
        return ShippableWork.NONE
    try:
        return ShippableWork.UNCOMMITTED if git.has_tracked_changes(path) else ShippableWork.NONE
    except (CommandFailedError, OSError) as exc:
        msg = f"could not read the uncommitted changes of {path}"
        raise WorktreeProbeUnverifiableError(msg) from exc


def worktree_holds_shippable_work(worktree: "Worktree") -> bool:
    return shippable_work_of(worktree) is not ShippableWork.NONE


def worktree_carrying_the_change(ticket: "Ticket") -> "Worktree | None":
    """The one checkout of *ticket* with commits ahead of its base; None when none, several, or one cannot be read."""
    try:
        ahead = [
            row
            for row in ticket_worktrees(ticket, include_parts=False)
            if row.claims_a_path and worktree_has_commits_ahead(row)
        ]
    except WorktreeProbeUnverifiableError:
        return None
    return ahead[0] if len(ahead) == 1 else None


def shipping_checkout(ticket: "Ticket") -> "Worktree | None":
    """The checkout whose head the ship reviews and pushes: the one carrying the change, else the dispatch one."""
    roots = ticket_worktrees(ticket, include_parts=False)
    if len(roots) == 1 and (row := roots[0]).claims_a_path and Path(row.checkout_path).is_dir():
        return row
    return worktree_carrying_the_change(ticket) or dispatch_worktree(ticket)


def _bearings(path: str, branch: str) -> dict[str, str]:
    bearings: dict[str, str] = {}
    if branch and branch not in NON_FEATURE_BRANCHES:
        bearings["ship_invoking_branch"] = branch
    if path:
        bearings["ship_invoking_path"] = path
    return bearings


def ship_bearings(path: str) -> dict[str, str]:
    """The checkout at *path* as the keys ``resolve_ship_worktree`` reads; an unreadable key is omitted."""
    branch = git.current_branch(repo=path)
    return _bearings(git.run(repo=path, args=["rev-parse", "--show-toplevel"]), branch)


def worktree_bearings(worktree: "Worktree") -> dict[str, str]:
    """*worktree* as the keys ``resolve_ship_worktree`` reads, from its row with no git, safe in a write window."""
    return _bearings(worktree.checkout_path if worktree.claims_a_path else "", worktree.branch)

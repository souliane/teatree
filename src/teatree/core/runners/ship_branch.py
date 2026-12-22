"""Reconcile a shipping worktree's recorded branch with its real git branch."""

import logging
from typing import TYPE_CHECKING

from teatree.core.forge_push import VERIFY_TIMEOUT_SECONDS
from teatree.core.gates.forge_scan_index import BranchScanIndex, active_branch_scan_index
from teatree.utils import git
from teatree.utils.git_run import run_with_status
from teatree.utils.run import CommandFailedError

if TYPE_CHECKING:
    from teatree.core.models.ticket import Ticket
    from teatree.core.models.worktree import Worktree

logger = logging.getLogger(__name__)


class ShipBranchRefusedError(RuntimeError):
    """The checkout's branch cannot be shipped under the ticket's one recorded branch."""


def resolve_and_reconcile_branch(ticket: "Ticket", worktree: "Worktree", repo_path: str) -> str:
    """Return the branch to ship: the recorded one once it is on the remote, else a valid rename of it.

    A detached HEAD or unrelated branch falls back to the recorded value. A ticket-prefixed rename of a branch the
    remote already holds takes the recorded name back, so the remote never gets a second branch for the ticket; a
    rename of a branch the remote does not hold yet is recorded instead.
    """
    recorded = worktree.branch
    current = git.current_branch(repo=repo_path)
    prefix = f"{ticket.ticket_number}-"
    if not current or current == "HEAD" or not current.startswith(prefix):
        if current and current != recorded:
            logger.warning(
                "Ship branch resolution for ticket %s: worktree at %s is on %r "
                "(detached or not prefixed %r) — falling back to recorded branch %r",
                ticket.ticket_number,
                repo_path,
                current,
                prefix,
                recorded,
            )
        return recorded
    if current == recorded:
        return current
    if _on_the_remote(repo_path, recorded):
        _take_back(worktree, current, recorded)
        return recorded
    logger.info(
        "Ship reconciling ticket %s worktree branch %r → %r (renamed in the worktree)",
        ticket.ticket_number,
        recorded,
        current,
    )
    worktree.record_branch(current)
    return current


def _on_the_remote(repo_path: str, branch: str) -> bool:
    if not git.remote_url(repo=repo_path):
        return False
    index = active_branch_scan_index() or BranchScanIndex()
    held = index.origin_has_branch(repo_path, branch, timeout=VERIFY_TIMEOUT_SECONDS)
    if held is None:
        msg = f"the remote could not be read to tell whether {branch!r} is already published, so nothing is shipped"
        raise ShipBranchRefusedError(msg)
    return held


def _take_back(worktree: "Worktree", current: str, recorded: str) -> None:
    """Put the checkout back on *recorded* at its own commit; refuse when *recorded* holds commits HEAD lacks."""
    repo_path = worktree.checkout_path
    if run_with_status(repo=repo_path, args=["rev-parse", "--verify", "--quiet", f"refs/heads/{recorded}"]).returncode:
        try:
            worktree.rename_branch(current, recorded)
        except CommandFailedError as exc:
            msg = f"the checkout could not be put back on the published {recorded!r}: {exc}"
            raise ShipBranchRefusedError(msg) from exc
        return
    if run_with_status(repo=repo_path, args=["merge-base", "--is-ancestor", recorded, "HEAD"]).returncode:
        msg = f"{recorded!r} is already published and holds commits {current!r} lacks, so nothing is shipped"
        raise ShipBranchRefusedError(msg)
    if (moved := run_with_status(repo=repo_path, args=["checkout", "-q", "-B", recorded])).returncode:
        msg = f"the checkout could not be put back on the published {recorded!r}: {moved.stderr.strip()}"
        raise ShipBranchRefusedError(msg)

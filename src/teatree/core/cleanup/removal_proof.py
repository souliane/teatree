"""Fail-closed proof shared by checkout-removal paths."""

from pathlib import Path
from typing import Literal

from django.core.exceptions import ImproperlyConfigured

from teatree.core.cleanup.cleanup_busy_guards import checkout_occupancy_reason
from teatree.core.cleanup.ignored_files import is_orchestration_debris
from teatree.core.cleanup.unshipped_work import UnshippedWork, probe_unshipped_work
from teatree.core.forge_pr_probe import find_open_pr_for_branch
from teatree.core.models import Ticket, Worktree
from teatree.core.worktree.branch_classification import effective_default_target
from teatree.core.worktree.branch_verdict import branch_landed_for_teardown
from teatree.core.worktree.worktree_paths import paths_match
from teatree.utils import git
from teatree.utils.git_sync import RemoteReadError, fetch_branch
from teatree.utils.run import CommandFailedError


class RemovalRefusedError(RuntimeError):
    pass


def _tip_landed(checkout: Path, ref: str, target: str) -> bool:
    return branch_landed_for_teardown(str(checkout), ref, target)


def _commit_refusal(checkout: Path, work: UnshippedWork, ref: str, target: str) -> str:
    if not work.unpushed_commits:
        return ""
    if f"refs/remotes/{target}" in work.live_refs and _tip_landed(checkout, ref, target):
        return ""
    return f"{len(work.unpushed_commits)} commit(s) on no live remote ref"


def _row_refusal(checkout: Path, row: Worktree | None, *, sweep: bool, target: str) -> str:
    ticket_id = row.ticket_id if row is not None else None
    for peer in Worktree.objects.sharing_checkout(checkout, ticket_id=ticket_id, path_matches=paths_match):
        if peer.ticket.state not in Ticket.finished_states():
            ticket_ref = peer.ticket.ticket_number or peer.ticket_id
            return f"in-flight ticket {ticket_ref} shares the checkout"
    if sweep and row is not None and row.ticket.state not in Ticket.finished_states():
        count = git.run_strict(repo=str(checkout), args=["rev-list", "--count", f"{target}..HEAD"])
        if count == "0":
            return "fresh checkout on an in-flight ticket"
    return ""


def _forge_refusal(checkout: Path, branch: str) -> str:
    if branch == git.DETACHED_HEAD:
        return ""
    probe = find_open_pr_for_branch(checkout, branch)
    if probe.is_found:
        return f"open merge request exists: {probe.url}"
    if probe.is_unknown:
        return "the forge cannot say whether a merge request is open"
    return ""


def _checked_branch(checkout: Path) -> str:
    branch = git.current_branch(str(checkout))
    if branch == git.DETACHED_HEAD:
        return git.run(repo=str(checkout), args=["symbolic-ref", "--short", "HEAD"]) or branch
    return branch


def _refresh_target(checkout: Path, clone: Path, work: UnshippedWork, ref: str) -> tuple[UnshippedWork, str]:
    target = effective_default_target(str(clone))
    if (
        not work.unreadable
        and work.unpushed_commits
        and not work.remote_unverified
        and f"refs/remotes/{target}" not in work.live_refs
    ):
        remote, target_branch = target.split("/", 1)
        fetch_branch(str(clone), target_branch, remote=remote)
        work = probe_unshipped_work(checkout, base_ref=ref)
    return work, target


def _file_refusal(work: UnshippedWork, operation: Literal["remove", "move"]) -> str:
    if work.unreadable:
        return work.unreadable
    paths = (
        work.ignored_paths
        if operation == "move"
        else [path for path in work.dirty_paths if not is_orchestration_debris(path)]
    )
    return f"{len(paths)} changed or ignored file(s): {', '.join(paths[:3])}" if paths else ""


def _overlay_refusal(checkout: Path, *, clone: Path, row: Worktree | None, sweep: bool, move: bool) -> str | None:
    """The installed overlay's verdict, ``""`` when it proves the checkout; ``None`` where no overlay judges."""
    from teatree.core.overlay_loader import first_offer

    try:
        proof = first_offer(lambda overlay: overlay.cleanup_proof)
    except ImproperlyConfigured:
        return "the overlay registry is unreadable, so the removal proof cannot be judged"
    if proof is None:
        return None
    if move:
        return proof.relocation_refusal(checkout, row.branch if row is not None else _checked_branch(checkout)) or ""
    branch = row.branch if row is not None else (_checked_branch(checkout) if checkout.is_dir() else None)
    return proof.removal_refusal(clone, checkout, branch, row, sweep=sweep) or ""


def _empty_checkout_refusal(checkout: Path, row: Worktree | None, *, sweep: bool) -> str | None:
    if sweep and row is not None and row.ticket.state not in Ticket.finished_states():
        return f"in-flight ticket {row.ticket.ticket_number or row.ticket_id} owns the checkout"
    return _row_refusal(checkout, row, sweep=False, target="")


def _work_refusal(checkout: Path, *, clone: Path, row: Worktree | None, sweep: bool, move: bool) -> str | None:
    """Why the files and commits in *checkout* are not proven to be elsewhere."""
    work = probe_unshipped_work(checkout)
    ref = "HEAD"
    if work.head_missing and (recovered := git.recovered_head_sha_after_ref_gone(str(checkout))):
        ref = recovered
        work = probe_unshipped_work(checkout, base_ref=ref)
    try:
        work, target = _refresh_target(checkout, clone, work, ref)
        if reason := _file_refusal(work, "move" if move else "remove"):
            return reason
        branch = _checked_branch(checkout)
        reason = _commit_refusal(checkout, work, ref if ref != "HEAD" else branch, target)
        if reason := reason or _row_refusal(checkout, row, sweep=sweep, target=target):
            return reason
    except (RuntimeError, CommandFailedError, RemoteReadError) as exc:
        return f"could not verify commits ({exc})"
    if work.remote_unverified:
        return "no remote answers"
    return "" if move else _forge_refusal(checkout, branch)


def _unproven_reason(checkout: Path, *, clone: Path, row: Worktree | None, sweep: bool, move: bool) -> str | None:
    judged = _overlay_refusal(checkout, clone=clone, row=row, sweep=sweep, move=move)
    if judged is not None:
        return judged
    if not checkout.is_dir():
        return ""
    try:
        empty = next(checkout.iterdir(), None) is None
    except OSError as exc:
        return f"could not read directory ({exc})"
    if empty:
        return _empty_checkout_refusal(checkout, row, sweep=sweep)
    return _work_refusal(checkout, clone=clone, row=row, sweep=sweep, move=move)


def removal_refusal(
    checkout: Path,
    *,
    clone: Path,
    row: Worktree | None = None,
    sweep: bool = False,
    operation: Literal["remove", "move"] = "remove",
) -> str:
    """Why *checkout* may not be removed or moved, or ``""`` when it may.

    Before anything is removed every commit must be on a branch or tag the remote returns now or be landed on the
    default branch, every changed or ignored file must be shipped or regenerable, and no merge request may be open for
    the branch. Automatic sweeps also keep fresh in-flight checkouts; explicit teardown does not apply that sweep
    policy. ``force`` bypasses the liveness, dirty-worktree, and commit guards; an overlay's removal proof still keeps
    every unshipped index or working-file change, commit, or open merge request.
    """
    reason = checkout_occupancy_reason(checkout, row) or _unproven_reason(
        checkout, clone=clone, row=row, sweep=sweep, move=operation == "move"
    )
    return f"{checkout}: not proven shipped — {reason}" if reason else ""

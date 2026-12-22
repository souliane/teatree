"""An author ticket's checkout runs on the branch its worktree row names, with its target merged in before a run works.

A clean checkout left on another branch goes back to its own.
"""

import logging
from pathlib import Path

from teatree.core.cleanup.unshipped_work import capture_unshipped_work
from teatree.core.modelkit import checkout_tree
from teatree.core.modelkit.phases import CHECKOUT_PHASES, normalize_phase
from teatree.core.models import PullRequest, Task, Ticket
from teatree.core.models.task_checkout import task_checkout_rows
from teatree.core.models.ticket_start_record import never_start
from teatree.core.models.ticket_wanted_record import wanted_refusal
from teatree.core.models.worktree_occupancy import _worktree_at, occupancy_holder, task_holder_id
from teatree.core.push.factory_commit_identity import identity_env
from teatree.core.review.approved_head import MERGE_FORWARD_FIXES, head_push
from teatree.core.task_parts.branches import is_part_branch
from teatree.core.worktree.branch_owner import worktree_repo_slug
from teatree.core.worktree.checkout_attest import checkout_rows
from teatree.core.worktree.target_branch import resolve_target_branch
from teatree.utils import git, git_run
from teatree.utils.env import scoped_environ
from teatree.utils.run import CommandFailedError
from teatree.utils.target_merge import fetch_target, merge_fetched_target

logger = logging.getLogger(__name__)


def off_ticket_branch(ticket: Ticket, path: str) -> tuple[str, str] | None:
    """``(the row's branch, the checkout's branch)`` when an author checkout sits on another branch, else ``None``.

    A detached head is a deliberate read of one commit, and a reviewer's checkout follows the request it reviews.
    """
    row = _worktree_at(ticket, path)
    if row is None or not row.branch or ticket.role != Ticket.Role.AUTHOR:
        return None
    current = git_run.run(repo=path, args=["symbolic-ref", "--quiet", "--short", "HEAD"])
    return (row.branch, current) if current and current != row.branch else None


def _held_by_this_run_alone(task: Task, path: str) -> bool:
    """The run holds the ticket's row of the checkout, and no other claim is live on any row of the same path."""
    mine = (task_holder_id(task), task.claimed_by_session)
    own = _worktree_at(task.ticket, path)
    holders = [occupancy_holder(row) for row in checkout_rows(path)]
    held = [(holder.holder, holder.holder_session) for holder in holders if holder is not None]
    return own is not None and occupancy_holder(own) is not None and all(holder == mine for holder in held)


def _proven_clean(path: str) -> bool:
    """Whether git says *path* holds no change; a status git could not give is not clean."""
    try:
        return not checkout_tree.is_dirty(Path(path))
    except CommandFailedError as exc:
        logger.warning("Checkout %s is left as it is: git could not read its status (%s)", path, exc)
        return False


def return_to_ticket_branch(task: Task, path: str) -> bool:
    """Switch a clean checkout the run holds back to its ticket's branch; ``True`` when it moved.

    The other branch keeps its work. A checkout the run does not hold is another run's to commit in, so it stays.
    """
    ticket = task.ticket
    if (drift := off_ticket_branch(ticket, path)) is None or not _held_by_this_run_alone(task, path):
        return False
    wanted, current = drift
    held = git_run.run(repo=path, args=["rev-parse", "--verify", "--quiet", f"refs/heads/{wanted}"])
    if not held or not _proven_clean(path):
        logger.warning(
            "Ticket %s: checkout %s is on %s, not on its branch %s, and was left there (%s)",
            ticket.pk,
            path,
            current,
            wanted,
            "uncommitted or unreadable work" if held else "the clone holds no such branch",
        )
        return False
    capture_unshipped_work(Path(path), branch=current, overlay=ticket.overlay)
    try:
        git_run.run_strict(repo=path, args=["switch", "--quiet", wanted])
    except CommandFailedError:
        logger.exception("Ticket %s: checkout %s could not be switched from %s to %s", ticket.pk, path, current, wanted)
        return False
    logger.warning("Ticket %s: checkout %s was on %s and is back on its branch %s", ticket.pk, path, current, wanted)
    return True


def _held_by_an_approval(ticket: Ticket, path: str, slug: str) -> str:
    """Why the target is not merged into *path*: its merge request's head is held and its merge does not need it."""
    head = git.head_sha(repo=path)
    urls = PullRequest.objects.live().filter(ticket=ticket, repo__iexact=slug).values_list("url", flat=True)
    return next((refusal for url in urls if (refusal := head_push(url, head, fixes=MERGE_FORWARD_FIXES).refusal)), "")


def _merge_the_target_into(ticket: Ticket, path: str, branch: str, slug: str) -> None:
    if git.current_branch(repo=path) != branch or not _proven_clean(path):
        return
    if held := _held_by_an_approval(ticket, path, slug):
        logger.warning("Ticket %s: the target is not merged into %s: %s", ticket.pk, path, held)
        return
    target = resolve_target_branch(ticket, path)
    if not fetch_target(path, target):
        logger.warning(
            "Ticket %s: %s could not be fetched into %s; the run starts from the branch", ticket.pk, target, path
        )
        return
    try:
        behind = git.rev_count(repo=path, range_spec=f"HEAD..{target}")
    except CommandFailedError:
        logger.warning("Ticket %s: how far %s is behind %s could not be read", ticket.pk, path, target)
        return
    if not behind:
        return
    with scoped_environ(identity_env()):
        update = merge_fetched_target(path, target)
    if update.conflict:
        logger.warning(
            "Ticket %s: %s conflicts with %s in %s; the run merges and resolves it", ticket.pk, branch, target, path
        )


def branch_hold(ticket: Ticket, *, phase: str) -> str | None:
    """Why no target is merged into *ticket*'s branch for a *phase* run: an admin said never, or the work is held."""
    if never_start(ticket) is not None:
        return f"an admin answered never on ticket {ticket.pk}"
    return wanted_refusal(ticket, phase=phase)


def merge_the_target_in(task: Task) -> None:
    """Before a run works on its ticket's branch, the target as the remote holds it now is merged in.

    So the run never meets the target's own fixes as failures to make again. A conflict is aborted and left to the run,
    whose brief names the paths to merge and resolve.
    """
    phase = normalize_phase(task.phase)
    if phase not in CHECKOUT_PHASES or task.ticket.role != Ticket.Role.AUTHOR:
        return
    if (held := branch_hold(task.ticket, phase=phase)) is not None:
        logger.warning("Ticket %s: its branch is left as it is, the work is held: %s", task.ticket.pk, held)
        return
    for row in task_checkout_rows(task):
        if not row.worktree_path or not row.branch or is_part_branch(row.branch):
            continue
        try:
            _merge_the_target_into(task.ticket, row.worktree_path, row.branch, worktree_repo_slug(row))
        except Exception:
            # An approval that cannot be read must not let a merge through that a push would carry onto it.
            logger.exception("Ticket %s: no target was merged into %s; the run starts from it", task.ticket.pk, row)

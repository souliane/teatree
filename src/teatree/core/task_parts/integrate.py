"""Merge the finished parts of a split ticket into its one branch, or say why they cannot be and change nothing."""

import logging
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path

from django.db import connection, transaction
from django.utils import timezone

from teatree.core.models import TaskPart, Ticket, Worktree
from teatree.core.models.ticket_worktree_checks import dispatch_worktree, worktree_tracked_dirty_path
from teatree.core.models.worktree_occupancy import occupancy_holder
from teatree.core.task_parts.errors import TaskPartError
from teatree.core.task_parts.specs import globs_cover
from teatree.path_helpers import PathHelpers
from teatree.utils import git, git_run
from teatree.utils.git_containment import gated_write
from teatree.utils.git_run import read_only_diff
from teatree.utils.git_worktree import remove_unless_git_keeps_it
from teatree.utils.run import CommandFailedError

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class Integrated:
    names: tuple[str, ...]
    head: str


def integrate_parts(ticket: Ticket) -> Integrated:
    if connection.in_atomic_block:
        msg = "the parts must be integrated after the surrounding database transaction commits"
        raise TaskPartError(msg)
    parts = list(TaskPart.objects.open_for(ticket).order_by("name"))
    if not parts:
        msg = f"ticket {ticket.pk} has no open parts"
        raise TaskPartError(msg)
    if working := [f"{part.name} ({why})" for part in parts if (why := part.waiting_on())]:
        msg = f"part {', '.join(working)} is not done: the parts are integrated when every one is"
        raise TaskPartError(msg)
    row = dispatch_worktree(ticket)
    if row is None:
        msg = f"ticket {ticket.pk} has no checkout to merge the parts into"
        raise TaskPartError(msg)
    paths = {
        Path(row.worktree_path),
        *(Path(part.worktree.worktree_path) for part in parts if part.worktree and part.worktree.worktree_path),
    }
    with ExitStack() as locks:
        for path in sorted(paths, key=str):
            if not locks.enter_context(PathHelpers.directory_lock(path, blocking=False)):
                msg = f"{path}: checkout is busy or unavailable during part integration"
                raise TaskPartError(msg)
        current = list(TaskPart.objects.open_for(ticket).select_related("worktree").order_by("name"))
        if [part.pk for part in current] != [part.pk for part in parts]:
            msg = "the ticket's open parts changed before integration; retry from their current state"
            raise TaskPartError(msg)
        parts = current
        row.refresh_from_db()
        _refuse_unsafe_merge(row, parts)
        before = git.run_strict(repo=row.worktree_path, args=["rev-parse", "HEAD"])
        names = _merge(row, parts, before=before)
        with transaction.atomic():
            for part in parts:
                part.integrated_at = timezone.now()
                part.save(update_fields=["integrated_at"])
        for part in parts:
            _drop_part_checkout(row, part)
        return Integrated(names, git.run_strict(repo=row.worktree_path, args=["rev-parse", "HEAD"]))


def _refuse_unsafe_merge(row: Worktree, parts: list[TaskPart]) -> None:
    problems = _ticket_checkout_problems(row)
    for part in parts:
        problems += _part_problems(row, part)
    if problems:
        raise TaskPartError("; ".join(problems))


def _ticket_checkout_problems(row: Worktree) -> list[str]:
    path = row.worktree_path
    if (on := git.current_branch(repo=path)) != row.branch:
        return [f"{path} is on {on or 'a detached HEAD'}, not on the ticket branch {row.branch}"]
    if worktree_tracked_dirty_path(row) is not None:
        return [f"{path} has uncommitted changes, so the parts cannot be merged into it"]
    if (holder := occupancy_holder(row)) is not None:
        return [f"{path} is held by {holder.describe()}"]
    return []


def _part_problems(row: Worktree, part: TaskPart) -> list[str]:
    checkout = part.worktree.worktree_path if part.worktree is not None else ""
    if part.worktree is None or not checkout or not Path(checkout).is_dir():
        return [f"part {part.name} has no checkout left to read"]
    if (holder := occupancy_holder(part.worktree)) is not None:
        return [f"part {part.name} is held by {holder.describe()}"]
    if worktree_tracked_dirty_path(part.worktree) is not None:
        return [f"part {part.name} has uncommitted changes in {checkout}"]
    changed = git.run_strict(
        repo=row.worktree_path, args=read_only_diff("--name-only", f"{part.base_sha}..{part.branch}")
    )
    if unowned := [file for file in changed.splitlines() if not globs_cover(part.globs, file)]:
        return [f"part {part.name} changed files it does not own: {', '.join(unowned)}"]
    return []


def _merge(row: Worktree, parts: list[TaskPart], *, before: str) -> tuple[str, ...]:
    path = row.worktree_path
    merged: list[str] = []
    for part in parts:
        message = f"Merge part {part.name} of ticket {part.ticket_id}"
        done = gated_write.merge(path, ["--no-ff", "-m", message, part.branch])
        if done.returncode != 0:
            raise _put_back(path, part, merged, before=before, failure=done.stderr or done.stdout)
        merged.append(part.name)
    return tuple(merged)


def _put_back(path: str, part: TaskPart, merged: list[str], *, before: str, failure: str) -> TaskPartError:
    files = git.run(repo=path, args=read_only_diff("--name-only", "--diff-filter=U")).splitlines()
    git_run.run_with_status(repo=path, args=["merge", "--abort"])
    git.run_strict(repo=path, args=["reset", "--hard", before])
    where = (
        f"on {', '.join(files)}"
        if files
        else f"({failure.strip().splitlines()[-1] if failure.strip() else 'git said nothing'})"
    )
    against = f"the parts {', '.join(merged)} or the ticket branch" if merged else "the ticket branch"
    return TaskPartError(
        f"part {part.name} collides with {against} {where}; the ticket branch is back at {before[:12]}"
    )


def _drop_part_checkout(row: Worktree, part: TaskPart) -> None:
    checkout = part.worktree.worktree_path if part.worktree is not None else ""
    try:
        remove_unless_git_keeps_it(row.worktree_path, checkout)
        git.run_strict(repo=row.worktree_path, args=["branch", "-d", part.branch])
    except CommandFailedError:
        logger.warning("The checkout or branch of part %s was left for the reaper: it holds files git kept", part.name)
        return
    if part.worktree is not None:
        part.worktree.delete()

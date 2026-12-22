"""The worktree-liveness KEEP guard, split out of :mod:`teatree.core.cleanup.cleanup`.

Lives in its own module so the teardown orchestrator stays under the
module-health LOC cap (mirrors ``cleanup_orphan_ref``). :func:`guard_live_worktree`
is the LIVENESS funnel every OPPORTUNISTIC reaper routes through: it
short-circuits :func:`teatree.core.cleanup.cleanup.cleanup_worktree` with
:class:`WorktreeBusyError` BEFORE any destructive step when the ticket has a live
session, an active/claimed task, an external-delivery lease, a recent E2E run, or
an explicit ``reaper_pinned`` pin.

The dirty-worktree guard and the committed-but-unpushed DATA-LOSS guards are a
different concern — they gate the git-removal step on on-disk / remote *git*
state — and stay in :mod:`teatree.core.cleanup.cleanup` next to the removal they protect.
"""

from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

from teatree.config import clone_root
from teatree.core.gates.reap_protection import worktree_protects_against_reap
from teatree.core.models import Worktree
from teatree.core.models.worktree_occupancy import occupancy_holder
from teatree.core.worktree.worktree_location import resolve_worktree_path
from teatree.core.worktree.worktree_paths import paths_match


class WorktreeBusyError(RuntimeError):
    """Raised by :func:`cleanup_worktree` when an OPPORTUNISTIC reap hits live work.

    A subclass of ``RuntimeError`` so existing ``except RuntimeError`` teardown
    handlers still catch it, while callers that want a distinct
    keep-with-warning (vs. the unsynced-work push/abandon path) can catch it
    specifically. Carries the human-readable keep reason from
    :func:`teatree.core.gates.reap_protection.worktree_protects_against_reap`.
    """


def checkout_occupancy_reason(checkout: Path, row: Worktree | None = None) -> str:
    """Read current checkout claims, including when the caller holds a stale row."""
    rows = Worktree.objects.exclude(occupied_by="").sharing_checkout(checkout, path_matches=paths_match)
    if row is not None and row.pk not in {candidate.pk for candidate in rows}:
        rows.extend(Worktree.objects.filter(pk=row.pk).exclude(occupied_by=""))
    for candidate in rows:
        if holder := occupancy_holder(candidate):
            return f"checkout occupied by {holder.describe()}"
    return ""


@contextmanager
def checkout_removal_lock(checkout: Path, worktree: Worktree | None = None) -> Generator[None]:
    from teatree.path_helpers import PathHelpers

    if not checkout.is_dir():
        yield
        return
    with PathHelpers.directory_lock(checkout.resolve(), blocking=False) as locked:
        if not locked:
            msg = f"{checkout}: kept — checkout is busy or could not be locked for removal"
            raise WorktreeBusyError(msg)
        rows = [
            row
            for row in Worktree.objects.select_related("ticket")
            if paths_match(row.worktree_path or resolve_worktree_path(clone_root(), row), checkout)
        ]
        if worktree is not None and worktree.pk not in {row.pk for row in rows}:
            rows.append(worktree)
        for row in rows:
            if not row.remember_materialized_checkout(checkout):
                msg = f"{checkout}: kept because another registration holds this checkout"
                raise WorktreeBusyError(msg)
        yield


def guard_live_worktree(
    worktree: Worktree, *, respect_liveness: bool, force: bool, checkout: Path | None = None
) -> None:
    """KEEP a worktree whose ticket has live work, before any destructive step.

    The funnel liveness guard every teardown caller routes through. An
    OPPORTUNISTIC reaper (clean-all, clean-merged, merge-sync cleanup,
    orphan-isolated-root) leaves ``respect_liveness`` on, so a worktree under
    live work — a live session, an active/claimed task, an external-delivery
    lease, a recent E2E run, or an explicit ``reaper_pinned`` — raises
    :class:`WorktreeBusyError` before docker-down / git-removal / DB-drop, and
    the caller keeps it with a warning.

    Explicit/FSM-driven teardown (``respect_liveness=False`` — the FSM has
    decided to tear this worktree down) and explicit abandon (``force=True``)
    bypass the guard. The data-loss guards (unpushed, dirty-worktree) are
    orthogonal and still apply on those paths.
    """
    checkout = checkout or Path(resolve_worktree_path(clone_root(), worktree))
    if reason := checkout_occupancy_reason(checkout, worktree):
        msg = f"{worktree.repo_path} ({worktree.branch}): kept — {reason}"
        raise WorktreeBusyError(msg)
    if force or not respect_liveness:
        return
    reason = worktree_protects_against_reap(worktree)
    if reason is not None:
        msg = f"{worktree.repo_path} ({worktree.branch}): kept — {reason} (live work)"
        raise WorktreeBusyError(msg)

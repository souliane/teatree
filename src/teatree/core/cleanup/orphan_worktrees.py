"""Reap orphaned RAW git worktrees that no teatree ``Worktree`` row tracks.

Sub-agents and coders create their own worktrees with a bare ``git worktree
add`` — no ``Worktree`` DB row. ``clean-all``'s row-driven reaper never iterates
them, so they accumulate indefinitely (a real host reached 183 of them). This
module is the gap-closing pass: discover every git worktree under the
workspace's main clones, subtract the DB-tracked set, and dispose of the
remainder under a safety-first policy.

Disposition per orphan (the data-loss contract is never bypassed). A
*merged / gone / no-unique-work* orphan — whose commits are already on
``origin/<default>``, or a detached worktree with nothing reachable only from it
— is recoverable from the default branch, so it is removed and pruned. A
*unique-unpushed-work* orphan carries commits absent from every remote: it is
KEPT with a warning (salvage it by pushing the branch — the snapshot-then-reap
path is gone; potentially-needed work is never destroyed). An
*uncommitted-changes* orphan (a live worktree an agent may be mid-task in) is
always KEPT — a clean removal would lose the dirty diff.

**Remote-state freshness is a precondition of every disposition here.** The
"is it on a remote?" probe is a local graph query over ``refs/remotes/*``, and
those refs go stale when a branch is deleted upstream by anything other than
this clone (a forge's auto-delete-on-merge, or a sibling clone). A stale
tracking ref makes unpushed work look pushed, which reaped genuinely-unmerged
branches. So each clone's remote-tracking refs are refreshed via
:func:`teatree.utils.git.fetch_all_prune` BEFORE any orphan in it is classified,
and a failed refresh fails CLOSED — every orphan in that clone is kept and
nothing is removed.
"""

import logging
import time
from contextlib import nullcontext
from pathlib import Path

from teatree.core.cleanup.checkout_registry import candidate_clones
from teatree.core.cleanup.cleanup_busy_guards import WorktreeBusyError, checkout_removal_lock
from teatree.core.cleanup.cleanup_liveness import editable_pth_liveness
from teatree.core.cleanup.orphan_checkouts import (
    db_tracked_worktree_paths,
    orphan_checkouts_for_clone,
    orphan_has_unique_work,
    orphan_is_dirty,
)
from teatree.core.cleanup.preview import preview_line
from teatree.core.cleanup.process_table import ProcessTable
from teatree.core.cleanup.removal_proof import removal_refusal
from teatree.core.cleanup.unshipped_work import capture_unshipped_work
from teatree.core.worktree.branch_classification import reset_forge_probe_cache
from teatree.core.worktree.venue_safe_registry import prune_worktrees
from teatree.utils import git
from teatree.utils.run import CommandFailedError

logger = logging.getLogger(__name__)


def _remove_orphan(repo: str, wt_path: str, branch: str) -> bool:
    """Remove the orphan worktree and prune the registry. Returns success."""
    if not git.worktree_remove(repo, wt_path):
        return False
    prune_worktrees(repo)
    if branch != git.DETACHED_HEAD:
        git.branch_delete(repo, branch)
    return True


def _keep_reason(repo: str, wt_path: str, branch: str) -> str | None:
    """Why removing this orphan would lose something, or ``None`` when it loses nothing."""
    if orphan_is_dirty(wt_path):
        return "uncommitted changes — never reaped"
    if (pth := editable_pth_liveness(Path(wt_path))).active or pth.unverifiable:
        return pth.reason
    if orphan_has_unique_work(repo, branch, wt_path):
        return "unpushed work not on any remote — push it to salvage, never reaped"
    return removal_refusal(Path(wt_path), clone=Path(repo), sweep=True) or None


def _reap_one_orphan(repo: str, wt_path: str, branch: str, *, dry_run: bool = False) -> str:
    """Dispose of one orphaned raw worktree under the keep-unproven-work policy.

    The capture runs before the FIRST return, so it covers every disposition — including
    the KEPT ones. It reads the checkout and writes elsewhere, and it never raises, so
    no verdict below depends on it; it is skipped under ``dry_run`` to keep a preview
    free of side effects.
    """
    label = f"{branch} ({wt_path})"
    if not dry_run:
        capture_unshipped_work(Path(wt_path), branch=branch)
    try:
        with nullcontext() if dry_run else checkout_removal_lock(Path(wt_path)):
            if (reason := _keep_reason(repo, wt_path, branch)) is not None:
                return f"KEPT orphan '{label}': {reason}"
            if dry_run:
                return preview_line(f"Reap orphan worktree (work already on remote): {label}", dry_run=True)
            if _remove_orphan(repo, wt_path, branch):
                return f"Reaped orphan worktree (work already on remote): {label}"
            return f"SKIPPED orphan '{label}': git worktree remove failed"
    except WorktreeBusyError as exc:
        return f"KEPT orphan '{label}': {exc}"


def _touched_within(wt_path: str, idle_days: float) -> bool:
    """A checkout written to or committed in within *idle_days*; unreadable counts as touched."""
    cutoff = time.time() - idle_days * 86400
    try:
        committed = git.run_strict_verbatim(repo=wt_path, args=["log", "-1", "--format=%ct"]).strip()
        return max(Path(wt_path).stat().st_mtime, float(committed or 0)) >= cutoff
    except (CommandFailedError, OSError, ValueError):
        return True


def reap_orphan_raw_worktrees(
    workspace: Path,
    *,
    dry_run: bool = False,
    idle_days: float | None = None,
    deadline: float | None = None,
    process_table: ProcessTable | None = None,
) -> list[str]:
    """Discover and dispose of raw git worktrees no ``Worktree`` row tracks.

    For every main clone teatree knows about, every linked worktree whose
    absolute path is NOT in the DB-tracked set is an orphan. Each is classified
    and disposed of by :func:`_reap_one_orphan`: a merged/gone orphan is reaped; an
    orphan with unpushed work or uncommitted changes is KEPT (never destroyed).
    The pass is resilient: a clone whose worktree registry cannot be read (corrupt
    / origin-less) is skipped with a warning rather than aborting the run.

    Before classifying ANY orphan in a clone, that clone's remote-tracking refs
    are refreshed (:func:`teatree.utils.git.fetch_all_prune`) so the
    absent-from-all-remotes probe cannot be fooled by a ref left stale by an
    upstream deletion. The fetch runs only for a clone that actually has orphan
    candidates, so a sweep with nothing to do stays offline-silent. A failed
    refresh fails CLOSED: the clone is skipped whole and none of its orphans are
    touched, because unknown remote state must never authorise a deletion.

    *idle_days*, the scheduled sweep's, leaves alone an orphan touched more recently;
    *deadline* stops the pass between clones and between orphans; *process_table* keeps an
    orphan a live process works in. A stash made in an orphan lives in the main clone's
    ``git stash list`` and stays there when the orphan is removed.
    """
    reset_forge_probe_cache()
    tracked = db_tracked_worktree_paths()
    cleaned: list[str] = []
    for repo in sorted(candidate_clones(workspace)):
        if deadline is not None and time.monotonic() >= deadline:
            cleaned.append(f"DEFERRED clone {repo} and later ones: pass budget exhausted")
            break
        try:
            orphans = orphan_checkouts_for_clone(repo, tracked)
        except CommandFailedError as exc:
            cleaned.append(f"SKIPPED clone {repo}: could not list worktrees ({exc})")
            continue
        if idle_days is not None:
            orphans = [orphan for orphan in orphans if not _touched_within(orphan.path, idle_days)]
        if not orphans:
            continue
        if not git.fetch_all_prune(repo):
            cleaned.append(
                f"SKIPPED clone {repo}: could not refresh remote refs (fetch --prune failed) — "
                f"keeping {len(orphans)} orphan(s), nothing reaped"
            )
            continue
        for orphan in orphans:
            if deadline is not None and time.monotonic() >= deadline:
                cleaned.append(f"DEFERRED the rest of {repo}: pass budget exhausted")
                break
            if process_table is not None and process_table.holds(Path(orphan.path)):
                cleaned.append(f"KEPT orphan '{orphan.branch} ({orphan.path})': a live process is working in it")
                continue
            cleaned.append(_reap_one_orphan(repo, orphan.path, orphan.branch, dry_run=dry_run))
    return cleaned

"""The protection gates every reaping pass must clear before it may act on a row.

Two guards decide, ahead of any git classification, that a registered worktree is off limits: the ownership exclusion
(a colleague's work on a product repo), and the liveness guard (a busy ticket, a live external-delivery lease, a
recent E2E run, an explicit ``reaper_pinned`` pin, a process working inside the dir). They live here, in one
predicate, because they are the SAME standard for every pass — and a second pass that re-derived them from their
parts would be free to drift into a weaker one. Both
:func:`~teatree.core.worktree.dead_row_release.plan_dead_row_release` and
:func:`~teatree.core.worktree.worktree_done.reap_done_worktree` ask it. None of these signals is mooted by the
checkout dying — :func:`~teatree.core.cleanup.cleanup_liveness._db_liveness_reason` reads only the database — so a
dead directory is a reason to ask the gates, never a reason to skip them.

The verdict is the gate plus its own reason; each caller renders it in its own
vocabulary (``SKIPPED`` / ``EXCLUDED`` / ``ACTIVE`` for the sweep, ``KEPT`` for the
narrow release) without re-deciding anything.
"""

from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from teatree.config import get_effective_settings
from teatree.core.cleanup.cleanup_liveness import worktree_liveness
from teatree.core.cleanup.cleanup_ownership import is_excluded_by_ownership
from teatree.core.models import Worktree
from teatree.core.overlay_loader import OverlayConfigResolver
from teatree.core.overlays.repo_ownership import resolve_repo_fix_mode
from teatree.core.overlays.review import RepoFixMode
from teatree.core.worktree.clone_paths import resolve_clone_path
from teatree.core.worktree.worktree_location import resolve_worktree_path


class ReapPreGate(StrEnum):
    """Which protection gate held a row back."""

    OWNERSHIP = "ownership"
    LIVENESS = "liveness"


@dataclass(frozen=True, slots=True)
class ReapPreGateVerdict:
    """The gate that fired and the phrase the caller reports for it."""

    gate: ReapPreGate
    reason: str


def reap_pre_gate(worktree: Worktree, *, workspace: Path, fsm_terminal: bool = False) -> ReapPreGateVerdict | None:
    """The gate protecting ``worktree`` from a reaping pass, or ``None`` when none does.

    Evaluated cheapest-first, and the first firing gate short-circuits:
    ownership (one ``git log`` on a colleague-facing repo, a no-op on a solo one) →
    liveness (DB signals, then the filesystem ones).

    ``fsm_terminal`` is threaded to :func:`worktree_liveness` for the post-merge
    teardown, whose own ceremony trips the busy-ticket and recent-commit signals. An
    ad-hoc sweep leaves it off and keeps the full protection.
    """
    repo_main = resolve_clone_path(workspace, worktree) or workspace / worktree.repo_path
    # The ROW's overlay, not the ambient one: an all-overlay sweep runs under
    # whichever overlay is active, and reading that overlay's repo mode
    # would reap a sibling overlay's colleague-owned worktree.
    settings = get_effective_settings(worktree.overlay or None)
    ownership = is_excluded_by_ownership(
        str(repo_main),
        worktree.branch,
        owner_aliases=settings.user_identity_aliases,
        fix_mode=_row_fix_mode(worktree, repo_main),
    )
    if ownership.excluded:
        return ReapPreGateVerdict(ReapPreGate.OWNERSHIP, ownership.reason)
    wt_path = Path(resolve_worktree_path(workspace, worktree))
    liveness = worktree_liveness(worktree, wt_path=wt_path, fsm_terminal=fsm_terminal)
    if liveness.active:
        return ReapPreGateVerdict(ReapPreGate.LIVENESS, liveness.reason)
    return None


def _row_fix_mode(worktree: Worktree, repo_main: Path) -> RepoFixMode:
    # A row whose overlay is not installed has no repo policy to read, so its repo counts as the factory's own.
    if worktree.overlay and worktree.overlay not in OverlayConfigResolver.all_names():
        return RepoFixMode.FIX
    return resolve_repo_fix_mode(str(repo_main), overlay=worktree.overlay or None)


__all__ = ["ReapPreGate", "ReapPreGateVerdict", "reap_pre_gate"]

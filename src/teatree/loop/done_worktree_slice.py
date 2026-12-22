"""The done-worktree step of the disk ladder, in bounded slices that resume where the last one stopped.

Only unoccupied rows whose ticket is in a terminal state are walked, in primary-key order, at most
:data:`MAX_ROWS_PER_SLICE` per slice and never past the caller's deadline. The marker keeps
the last row handled, so the next slice starts after it, and the row being reaped right now,
so a slice killed inside one row skips that row once instead of dying on it every time.

Each row passes the removal gate before the reaper sees it: a checkout whose work is not
proven landed is kept, and a wiped checkout gets one line in the deletion ledger. A ledger
that cannot be written keeps every row.

``clean-all`` keeps the unbounded :func:`~teatree.core.worktree.worktree_done.reap_done_worktrees_detailed`:
it also judges live-ticket rows (the squash-merged signal, dead checkouts), which this
prefiltered walk leaves to it.
"""

import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from teatree.core.cleanup.deletion_ledger import ledger_writable, record_deletion
from teatree.core.cleanup.disk_usage import dir_size_bytes
from teatree.core.cleanup.removal_gate import removal_decision
from teatree.core.models import Ticket, Worktree
from teatree.core.worktree.worktree_done import done_sweep_probe_scope, reap_or_report
from teatree.core.worktree.worktree_location import resolve_worktree_path

if TYPE_CHECKING:
    from teatree.core.models.resource_pressure_marker import ResourcePressureMarker

logger = logging.getLogger(__name__)

MAX_ROWS_PER_SLICE = 20
LEDGER_SOURCE = "done-worktree-slice"
_CURSOR_FIELDS = ("disk_reclaim_worktree_cursor", "disk_reclaim_worktree_inflight")


@dataclass(frozen=True, slots=True)
class DoneWorktreeSlice:
    handled: int
    finished: bool
    lines: tuple[str, ...]


def reap_done_worktree_slice(
    marker: "ResourcePressureMarker",
    workspace: Path,
    *,
    deadline: float,
    max_rows: int = MAX_ROWS_PER_SLICE,
) -> DoneWorktreeSlice:
    """Reap the next terminal-ticket rows after the marker's cursor; ``finished`` once none remain."""
    lines: list[str] = []
    if (stuck := marker.disk_reclaim_worktree_inflight) is not None:
        lines.append(f"SKIPPED wt#{stuck}: an earlier pass stopped while reaping it")
        _advance(marker, stuck)
    batch = list(
        Worktree.objects.filter(
            ticket__state__in=Ticket.finished_states(),
            pk__gt=marker.disk_reclaim_worktree_cursor,
            occupied_by="",
        )
        .select_related("ticket")
        .order_by("pk")[: max_rows + 1]
    )
    handled = 0
    with done_sweep_probe_scope():
        for worktree in batch:
            if handled >= max_rows or time.monotonic() >= deadline:
                return DoneWorktreeSlice(handled=handled, finished=False, lines=tuple(lines))
            # Read before reaping: a reaped row is deleted, and Django leaves its ``pk`` as ``None``.
            pk = worktree.pk
            marker.disk_reclaim_worktree_inflight = pk
            marker.save(update_fields=["disk_reclaim_worktree_inflight"])
            lines.append(_gated_reap(worktree, workspace))
            _advance(marker, pk)
            handled += 1
    marker.disk_reclaim_worktree_cursor = 0
    marker.save(update_fields=["disk_reclaim_worktree_cursor"])
    return DoneWorktreeSlice(handled=handled, finished=True, lines=tuple(lines))


def _gated_reap(worktree: Worktree, workspace: Path) -> str:
    """Reap one row only when the removal gate allows it; record a wiped checkout in the ledger."""
    try:
        checkout = Path(resolve_worktree_path(workspace, worktree))
    except Exception:  # an unresolvable row is kept for a later pass
        logger.exception("resolving checkout for wt#%s failed", worktree.pk)
        return f"KEPT wt#{worktree.pk} '{worktree.branch}': its checkout path could not be resolved"
    decision = removal_decision(checkout)
    if not decision.allowed:
        return f"KEPT wt#{worktree.pk} '{worktree.branch}': {decision.label} [checkout: {checkout}]"
    if not ledger_writable():
        return f"KEPT wt#{worktree.pk} '{worktree.branch}': the deletion ledger is not writable"
    on_disk = checkout.is_dir()
    size = dir_size_bytes(checkout) if on_disk else 0
    outcome = reap_or_report(worktree, workspace=workspace, dry_run=False)
    if outcome.action == "wiped" and on_disk:
        try:
            record_deletion(
                checkout, size_bytes=size, verdict=decision.verdict, evidence=decision.evidence, source=LEDGER_SOURCE
            )
        except OSError:
            logger.exception("recording the deletion of %s failed", checkout)
    return outcome.label


def _advance(marker: "ResourcePressureMarker", pk: int) -> None:
    marker.disk_reclaim_worktree_cursor = max(marker.disk_reclaim_worktree_cursor, pk)
    marker.disk_reclaim_worktree_inflight = None
    marker.save(update_fields=list(_CURSOR_FIELDS))


__all__ = ["MAX_ROWS_PER_SLICE", "DoneWorktreeSlice", "reap_done_worktree_slice"]

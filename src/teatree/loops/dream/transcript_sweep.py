"""Delete the transcript and session files that are in a deletable state.

The disk reclaim calls :func:`sweep_transcripts` with ``RECLAIM_DELETABLE`` and the conversations open
work would resume; the state of every file comes from the shared census. Curated
memory is never listed, a symlink is never followed or removed, and every deletion writes one
line to the deletion ledger. Nothing here runs a dream pass.
"""

import logging
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from django.apps import apps

from teatree.core.cleanup.deletion_ledger import ledger_writable, record_deletion
from teatree.loops.dream.transcript_files import TranscriptFile, TranscriptRoots, contained, session_files_now
from teatree.loops.dream.transcript_retention import RECLAIM_DELETABLE, TranscriptCensus, TranscriptState

logger = logging.getLogger(__name__)

SWEEP_BUDGET_SECONDS = 20.0
SWEEP_MAX_DELETIONS = 5_000


@dataclass(frozen=True, slots=True)
class SweepKind:
    """Who sweeps and which states that caller may delete."""

    source: str
    deletable: frozenset[TranscriptState]


RECLAIM_SWEEP = SweepKind(source="disk-reclaim", deletable=RECLAIM_DELETABLE)


@dataclass(slots=True)
class SweepResult:
    deleted: int = 0
    freed_bytes: int = 0
    stopped: str = ""
    more: bool = False
    kept_by_state: dict[str, int] = field(default_factory=dict)

    @property
    def summary(self) -> str:
        kept = ", ".join(f"{count} {state}" for state, count in sorted(self.kept_by_state.items())) or "none"
        tail = f"; stopped: {self.stopped}" if self.stopped else ""
        return f"{self.deleted} transcript file(s) deleted, {self.freed_bytes / 1e6:.1f} MB; kept: {kept}{tail}"


def _evidence(item: TranscriptFile, census: TranscriptCensus) -> str:
    written = datetime.fromtimestamp(item.mtime, tz=UTC).isoformat(timespec="seconds")
    session = datetime.fromtimestamp(census.now - census.idle(item), tz=UTC).isoformat(timespec="seconds")
    cursor = census.cursor(item)
    read = (
        f"read to byte {cursor.offset} at {cursor.last_dreamed_at.isoformat(timespec='seconds')}"
        if cursor is not None
        else "never read by a dream pass"
    )
    return f"last written {written}; session last active {session}; {read}"


def _forget_cursor(item: TranscriptFile) -> None:
    apps.get_model("core", "DreamTranscriptCursor").objects.forget(root=item.root.value, relative_path=item.relative)


def _changed_since_census(item: TranscriptFile, census: TranscriptCensus, roots: TranscriptRoots) -> str | None:
    """Why *item* may no longer be deleted, read again right before the unlink, or None when it still may.

    A symlink anywhere between its root and the file, a file that is not the one the census saw (inode, size,
    mtime), or a session that holds a file written or created since the census (it was resumed) keeps it.
    """
    depth = len(Path(item.relative).parts)
    base = item.path.parents[depth - 1] if depth else item.path
    if not contained(item.path, base):
        return "SYMLINKED-PATH"
    try:
        now = item.path.lstat()
    except OSError:
        return "GONE"
    if (now.st_ino, now.st_size, now.st_mtime) != (item.inode, item.size, item.mtime):
        return "CHANGED"
    last = census.last_activity.get(item.session, item.mtime)
    known = {sibling.path for sibling in census.files if sibling.session == item.session}
    for path in session_files_now(roots, item.root, item.session):
        try:
            written = path.lstat().st_mtime
        except OSError:
            continue
        if path not in known or written > last:
            return "SESSION-RESUMED"
    return None


def sweep_transcripts(
    kind: SweepKind,
    *,
    resumable: frozenset[str],
    roots: TranscriptRoots | None = None,
    deadline: float | None = None,
    dry_run: bool = False,
) -> SweepResult:
    """Delete the files whose state *kind* may delete, keeping every *resumable* conversation, within a budget."""
    result = SweepResult()
    if not dry_run and not ledger_writable():
        result.stopped = "the deletion ledger is not writable"
        return result
    stop_at = time.monotonic() + SWEEP_BUDGET_SECONDS if deadline is None else deadline
    listed_roots = roots or TranscriptRoots.default()
    census = TranscriptCensus.take(listed_roots, resumable=resumable)
    for item in census.files:
        if time.monotonic() >= stop_at:
            result.stopped = "the wall-clock budget ran out; the next pass continues"
            result.more = True
            break
        if result.deleted >= SWEEP_MAX_DELETIONS:
            result.stopped = "the item cap was reached; the next pass continues"
            result.more = True
            break
        state = census.state(item)
        if state not in kind.deletable:
            result.kept_by_state[state.value] = result.kept_by_state.get(state.value, 0) + 1
            continue
        if not dry_run:
            if (changed := _changed_since_census(item, census, listed_roots)) is not None:
                result.kept_by_state[changed] = result.kept_by_state.get(changed, 0) + 1
                continue
            try:
                item.path.unlink()
            except OSError:
                logger.exception("deleting %s failed; it is left for the next pass", item.path)
                continue
        # Counted as soon as it is gone, so the item cap bounds the unlinks even when the ledger cannot be written.
        result.deleted += 1
        result.freed_bytes += item.size
        if not dry_run and not _record(item, state, census, kind):
            result.stopped = "the deletion ledger could not be written; the next pass continues"
            result.more = True
            break
    return result


def _record(item: TranscriptFile, state: TranscriptState, census: TranscriptCensus, kind: SweepKind) -> bool:
    """Write the ledger line of a deleted file and forget its cursor; False when the ledger write failed."""
    try:
        record_deletion(
            item.path,
            size_bytes=item.size,
            verdict=state.value,
            evidence=_evidence(item, census),
            source=kind.source,
        )
    except OSError:
        logger.exception("recording the deletion of %s failed; the pass stops", item.path)
        return False
    finally:
        _forget_cursor(item)
    return True


__all__ = [
    "RECLAIM_SWEEP",
    "SWEEP_BUDGET_SECONDS",
    "SWEEP_MAX_DELETIONS",
    "SweepKind",
    "SweepResult",
    "sweep_transcripts",
]

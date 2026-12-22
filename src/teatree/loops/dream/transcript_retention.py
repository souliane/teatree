"""The one classifier that says what state a transcript or session file is in.

The dream scanner and both sweeps take a :class:`TranscriptCensus` and ask it for each
file's state, so they cannot disagree about a file. Every age rule measures the idle time of
the file's whole SESSION (its newest write, sub-agents and task outputs included), so a
long-running session keeps all its files. A file is dreamed only when its own cursor shows it
was read to its end after its last write; a missing or unreadable cursor means not dreamed.
"""

import logging
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING

from django.apps import apps

from teatree.loops.dream.transcript_files import TranscriptFile, TranscriptRoots, transcript_files

if TYPE_CHECKING:
    from teatree.core.models.dream_transcript_cursor import DreamTranscriptCursor

logger = logging.getLogger(__name__)

SECONDS_PER_DAY = 86_400.0
ACTIVE_WINDOW_SECONDS = 3_600.0
TRANSCRIPT_RETENTION_DAYS = 30.0


class TranscriptState(StrEnum):
    ACTIVE = "ACTIVE"
    DREAM_PENDING = "DREAM-PENDING"
    DREAMED = "DREAMED"
    EXPIRED = "EXPIRED"
    #: Past the retention, but an open task or a pending owner question would resume its conversation.
    RESUMABLE = "RESUMABLE"


#: What the disk reclaim deletes. Nothing else is deletable.
RECLAIM_DELETABLE: frozenset[TranscriptState] = frozenset({TranscriptState.EXPIRED})


def classify(item: TranscriptFile, *, idle: float, dreamed: bool, resumable: bool = False) -> TranscriptState:
    """The state of *item*, whose session has gone unwritten for *idle* seconds; *dreamed* is its own cursor's word."""
    if idle >= TRANSCRIPT_RETENTION_DAYS * SECONDS_PER_DAY:
        return TranscriptState.RESUMABLE if resumable else TranscriptState.EXPIRED
    if idle < ACTIVE_WINDOW_SECONDS:
        return TranscriptState.ACTIVE
    if not (item.dreamable and dreamed):
        return TranscriptState.DREAM_PENDING
    return TranscriptState.DREAMED


def _read_cursors() -> "dict[tuple[str, str], DreamTranscriptCursor]":
    try:
        return apps.get_model("core", "DreamTranscriptCursor").objects.by_key()
    except Exception:  # an unreadable cursor table is the same as no read on record
        logger.exception("reading the dream transcript cursors failed; no transcript counts as dreamed")
        return {}


@dataclass(frozen=True)
class TranscriptCensus:
    """One look at every transcript file, each session's newest write, and each file's dream cursor."""

    files: tuple[TranscriptFile, ...]
    cursors: "Mapping[tuple[str, str], DreamTranscriptCursor]"
    now: float
    last_activity: Mapping[str, float] = field(default_factory=dict)
    resumable: frozenset[str] = frozenset()

    @classmethod
    def take(
        cls, roots: TranscriptRoots | None = None, *, resumable: frozenset[str] = frozenset()
    ) -> "TranscriptCensus":
        files = tuple(transcript_files(roots or TranscriptRoots.default()))
        last_activity: dict[str, float] = {}
        for item in files:
            last_activity[item.session] = max(last_activity.get(item.session, 0.0), item.mtime)
        return cls(
            files=files,
            cursors=_read_cursors(),
            now=time.time(),
            last_activity=last_activity,
            resumable=resumable,
        )

    def cursor(self, item: TranscriptFile) -> "DreamTranscriptCursor | None":
        return self.cursors.get((item.root.value, item.relative))

    def idle(self, item: TranscriptFile) -> float:
        return self.now - self.last_activity.get(item.session, item.mtime)

    def dreamed(self, item: TranscriptFile) -> bool:
        cursor = self.cursor(item)
        return cursor is not None and cursor.covers(inode=item.inode, size=item.size, mtime=item.mtime)

    def state(self, item: TranscriptFile) -> TranscriptState:
        resumable = item.conversation in self.resumable
        return classify(item, idle=self.idle(item), dreamed=self.dreamed(item), resumable=resumable)

    def unread(self) -> list[TranscriptFile]:
        """The files the dream pass reads next: dreamable, not expired, and not read to their end."""
        return [
            item
            for item in self.files
            if item.dreamable and self.state(item) is not TranscriptState.EXPIRED and not self.dreamed(item)
        ]


__all__ = [
    "ACTIVE_WINDOW_SECONDS",
    "RECLAIM_DELETABLE",
    "TRANSCRIPT_RETENTION_DAYS",
    "TranscriptCensus",
    "TranscriptState",
    "classify",
]

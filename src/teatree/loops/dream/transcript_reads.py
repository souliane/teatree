"""Read only the part of a transcript a dream pass has not read yet, and move its cursor once it is distilled.

A read starts at the file's cursor (or at 0 for a file that was replaced, cut or rewritten)
and stops at the size the census saw. A half-written last line of a file still being written
is left for the next pass. A Slack DM member carries the ids of the messages it rendered, and
the Slack watermark moves to the newest id below which every message was distilled. A card member
carries its card and its newest activity, and the card watermark moves the same way.
"""

import hashlib
import logging
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import chain

from django.apps import apps

from teatree.core.models.dream_transcript_cursor import HEAD_DIGEST_BYTES, CursorPosition
from teatree.loops.dream.transcript_files import TranscriptFile
from teatree.loops.dream.transcript_retention import ACTIVE_WINDOW_SECONDS, TranscriptCensus

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class TranscriptSpan:
    """The unread part of one file: from *start* to the size the census saw at *observed_at*."""

    file: TranscriptFile
    start: int
    observed_at: float


@dataclass(frozen=True, slots=True)
class FileReadMark:
    """Where one file's cursor moves once the read that produced it is distilled."""

    position: CursorPosition
    dreamt_at: float


@dataclass(frozen=True, slots=True)
class SlackReadMark:
    """The owner DM ids one rendered Slack member carried."""

    message_ids: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class CardReadMark:
    card_id: int
    activity_at: datetime


type ReadMark = FileReadMark | SlackReadMark | CardReadMark


@dataclass(frozen=True, slots=True)
class SpanText:
    """What one read yielded: the new text, and the mark that consumes it."""

    text: str
    mark: FileReadMark


def _head_digest(data: bytes) -> str:
    return hashlib.sha256(data[:HEAD_DIGEST_BYTES]).hexdigest()


def unread_span(census: TranscriptCensus, item: TranscriptFile) -> TranscriptSpan:
    """Where reading *item* starts: its cursor, unless the file is not the one the cursor read."""
    cursor = census.cursor(item)
    start = 0
    if cursor is not None:
        try:
            with item.path.open("rb") as handle:
                head = handle.read(cursor.head_length)
        except OSError:
            head = b""
        start = cursor.resume_offset(inode=item.inode, size=item.size, head_digest=_head_digest(head))
    return TranscriptSpan(file=item, start=start, observed_at=census.now)


def whole_file_span(census: TranscriptCensus, item: TranscriptFile) -> TranscriptSpan:
    return TranscriptSpan(file=item, start=0, observed_at=census.now)


def read_span(span: TranscriptSpan) -> SpanText | None:
    """The bytes from the span's start to the size the census saw, cut back to the last full line while written."""
    item = span.file
    try:
        with item.path.open("rb") as handle:
            head = handle.read(min(span.start, HEAD_DIGEST_BYTES)) if span.start else b""
            handle.seek(span.start)
            chunk = handle.read(max(item.size - span.start, 0))
    except OSError:
        return None
    still_written = span.observed_at - item.mtime < ACTIVE_WINDOW_SECONDS
    if chunk and not chunk.endswith(b"\n") and still_written:
        chunk = chunk[: chunk.rfind(b"\n") + 1]
    end = span.start + len(chunk)
    leading = (head + chunk) if span.start < HEAD_DIGEST_BYTES else head
    position = CursorPosition(
        root=item.root.value,
        relative_path=item.relative,
        inode=item.inode,
        size=item.size,
        offset=end,
        head_digest=_head_digest(leading[: min(end, HEAD_DIGEST_BYTES)]),
    )
    return SpanText(text=chunk.decode("utf-8", errors="replace"), mark=FileReadMark(position, span.observed_at))


def newest_lines(text: str, cap: int) -> tuple[str, int]:
    """The newest whole lines of *text* that fit in *cap* characters, and how many characters were left out."""
    if len(text) <= cap:
        return text, 0
    kept: list[str] = []
    used = 0
    for line in reversed(text.splitlines()):
        if used + len(line) + 1 > cap:
            break
        kept.append(line)
        used += len(line) + 1
    newest = "\n".join(reversed(kept)) if kept else text[-cap:]
    return newest, len(text) - len(newest)


def contiguous_watermark[Position: (int, datetime)](
    consolidated: Iterable[Position], carried: Iterable[Position]
) -> Position | None:
    """The newest carried position below which every carried one was consolidated; ``None`` when the oldest was not."""
    done = set(consolidated)
    reached = None
    for position in sorted(set(carried)):
        if position not in done:
            break
        reached = position
    return reached


def commit_read_marks(*, consolidated: Iterable[ReadMark], carried: Iterable[ReadMark]) -> int:
    """Move every distilled file's cursor, the Slack watermark and the card watermark; returns the cursors moved."""
    cursor_model = apps.get_model("core", "DreamTranscriptCursor")
    marker_model = apps.get_model("core", "DreamRunMarker")
    moved = 0
    consolidated = list(consolidated)
    carried = list(carried)
    for mark in consolidated:
        if isinstance(mark, FileReadMark):
            cursor_model.objects.record_read(mark.position, dreamt_at=datetime.fromtimestamp(mark.dreamt_at, tz=UTC))
            moved += 1
    message_ids = _slack_ids(consolidated), _slack_ids(carried)
    if (watermark := contiguous_watermark(*message_ids)) is not None:
        marker_model.objects.advance_slack_dm_watermark(watermark)
    activity = _card_activity(consolidated), _card_activity(carried)
    if (card_watermark := contiguous_watermark(*activity)) is not None:
        marker_model.objects.advance_card_watermark(card_watermark)
    return moved


def _slack_ids(marks: Iterable[ReadMark]) -> list[int]:
    return list(chain.from_iterable(mark.message_ids for mark in marks if isinstance(mark, SlackReadMark)))


def _card_activity(marks: Iterable[ReadMark]) -> list[datetime]:
    return [mark.activity_at for mark in marks if isinstance(mark, CardReadMark)]


__all__ = [
    "CardReadMark",
    "FileReadMark",
    "ReadMark",
    "SlackReadMark",
    "SpanText",
    "TranscriptSpan",
    "commit_read_marks",
    "contiguous_watermark",
    "newest_lines",
    "read_span",
    "unread_span",
    "whole_file_span",
]

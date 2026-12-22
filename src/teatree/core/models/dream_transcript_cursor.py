"""How far the dream pass has read each transcript file, so a long session is re-dreamt only on its new part.

One row per file, keyed by the root it was listed under and its path relative to that root.
The row is written in the same transaction as the ledger rows the read produced, and only
for a read that was actually distilled: a deferred or failed read leaves the row where it was.
"""

import datetime as dt
from dataclasses import dataclass
from typing import ClassVar

from django.db import models

#: How many leading bytes the head digest covers; a file rewritten in place changes them.
HEAD_DIGEST_BYTES = 4096


@dataclass(frozen=True, slots=True)
class CursorPosition:
    """Where one read of one file stopped, and what the file looked like when it was read."""

    root: str
    relative_path: str
    inode: int
    size: int
    offset: int
    head_digest: str


class DreamTranscriptCursorManager(models.Manager["DreamTranscriptCursor"]):
    def by_key(self) -> dict[tuple[str, str], "DreamTranscriptCursor"]:
        return {(row.root, row.relative_path): row for row in self.all()}

    def record_read(self, position: CursorPosition, *, dreamt_at: dt.datetime) -> None:
        self.update_or_create(
            root=position.root,
            relative_path=position.relative_path,
            defaults={
                "inode": position.inode,
                "size": position.size,
                "offset": position.offset,
                "head_digest": position.head_digest,
                "last_dreamed_at": dreamt_at,
            },
        )

    def forget(self, *, root: str, relative_path: str) -> None:
        self.filter(root=root, relative_path=relative_path).delete()


class DreamTranscriptCursor(models.Model):
    root = models.CharField(max_length=32)
    relative_path = models.CharField(max_length=1024)
    inode = models.PositiveBigIntegerField(default=0)
    #: The file's size when the read was taken; ``offset`` stops short of it on a half-written last line.
    size = models.PositiveBigIntegerField(default=0)
    offset = models.PositiveBigIntegerField(default=0)
    head_digest = models.CharField(max_length=64, blank=True, default="")
    last_dreamed_at = models.DateTimeField()

    objects: ClassVar[DreamTranscriptCursorManager] = DreamTranscriptCursorManager()

    class Meta:
        db_table = "teatree_dream_transcript_cursor"
        constraints: ClassVar = [
            models.UniqueConstraint(fields=["root", "relative_path"], name="dream_transcript_cursor_one_row_per_file"),
        ]

    def __str__(self) -> str:
        return f"dream-cursor<{self.root}:{self.relative_path}@{self.offset}>"

    @property
    def head_length(self) -> int:
        return min(self.offset, HEAD_DIGEST_BYTES)

    def covers(self, *, inode: int, size: int, mtime: float) -> bool:
        """Whether the file as stat'ed now was read to its end after its last write."""
        return inode == self.inode and size == self.offset and self.last_dreamed_at.timestamp() > mtime

    def resume_offset(self, *, inode: int, size: int, head_digest: str) -> int:
        """Where the next read starts: the stored offset, or 0 for a file that was replaced, cut or rewritten."""
        if inode != self.inode or size < self.offset or head_digest != self.head_digest:
            return 0
        return self.offset


__all__ = ["HEAD_DIGEST_BYTES", "CursorPosition", "DreamTranscriptCursor", "DreamTranscriptCursorManager"]

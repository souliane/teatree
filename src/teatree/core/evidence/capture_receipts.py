"""Identify the bytes verified by an upload at their path inside a capture run."""

import hashlib
import os
import stat
import tempfile
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from teatree.core.worktree.worktree_env import E2E_CAPTURE_CACHE

if TYPE_CHECKING:
    from teatree.core.models.ticket import Ticket

POSTED_CAPTURES = "e2e_posted_captures"


@dataclass(frozen=True, slots=True)
class CaptureVersion:
    path: Path
    relative_path: Path
    digest: str
    stamp: tuple[int, int, int, int]

    @property
    def key(self) -> str:
        return f"{self.relative_path}:{self.digest}"

    @classmethod
    def read(cls, path: Path, *, original: Path | None = None) -> "CaptureVersion | None":
        location = original or path
        root = next(
            (
                p
                for p in location.parents
                if p.name == E2E_CAPTURE_CACHE.name and p.parent.name == E2E_CAPTURE_CACHE.parent.name
            ),
            None,
        )
        if root is None:
            return None
        try:
            descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(descriptor, "rb") as stream:
                before = os.fstat(stream.fileno())
                if not stat.S_ISREG(before.st_mode):
                    return None
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
            version = cls(path, location.relative_to(root), digest, cls._stamp(before))
            return version if version.stamp == cls._stamp(path.lstat()) else None
        except OSError:
            return None

    @staticmethod
    def _stamp(info: os.stat_result) -> tuple[int, int, int, int]:
        return info.st_dev, info.st_ino, info.st_size, info.st_ctime_ns

    def still_current(self) -> bool:
        current = self.read(self.path)
        return current is not None and current.stamp == self.stamp and current.digest == self.digest

    def release(self) -> bool:
        """Move the name aside before checking what will actually be unlinked."""
        staging = Path(tempfile.mkdtemp(prefix=".capture-release-", dir=self.path.parent))
        held = staging / self.path.name
        try:
            self.path.rename(held)
            moved = self.read(held, original=self.path)
            if moved is not None and moved.key == self.key and moved.still_current():
                held.unlink()
                return True
            # A newer writer may already have reclaimed the original name. Keep both in that case.
            with suppress(OSError):
                os.link(held, self.path, follow_symlinks=False)
                held.unlink()
            return False
        finally:
            with suppress(OSError):
                staging.rmdir()


@dataclass(slots=True)
class CapturedUploads:
    """Verified uploads for one forge repository, pending confirmation of the note."""

    embeds: dict[str, str] = field(default_factory=dict)

    def remember(self, version: CaptureVersion | None, embed: str) -> None:
        if version is not None and version.still_current():
            self.embeds[version.key] = embed

    def record(self, ticket: "Ticket", note_url: str, body: str) -> None:
        keys = sorted(key for key, embed in self.embeds.items() if embed in body)
        if keys:
            ticket.merge_extra(merge_into_dicts={POSTED_CAPTURES: {note_url: keys}})

    @staticmethod
    def retire(ticket: "Ticket", note_url: str) -> None:
        """Withdraw the old proof before the note can change on the forge."""
        ticket.merge_extra(pop_keys=[(POSTED_CAPTURES, note_url)])

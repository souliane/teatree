"""A bounded, resumable read of the Socket Mode event queue.

A tick claims the live queue by renaming it to a uniquely named file, takes at most ``limit``
records from a durable byte cursor, and none once its ``deadline`` is within ``RECORD_RESERVE_SECONDS``,
and moves the cursor only when the caller reports a record committed, so a tick that stops anywhere
re-reads at most the one record it did not report.
The cursor names its claim, so a stale offset can never apply to a later file that reuses a name
or an inode. One consumer reads at a time (``flock``); a second finds an empty slice.
The receiver writes every overlay's records into one file, so :meth:`SlicedQueue.for_overlay` first moves
them to one file per overlay under a short blocking lock: no overlay's slice waits on another's.
"""

import fcntl
import json
import uuid
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from time import monotonic

from teatree.types import ts_seconds

# One record is a Slack thread read plus its row writes, and it must finish before the tick's shared deadline.
RECORD_RESERVE_SECONDS = 15
MAX_RECORD_ATTEMPTS = 3
_CLAIM_ID = "[0-9a-f]" * 32


def retried(record: dict) -> dict | None:
    """*record* counting one more failed attempt, or ``None`` once it has failed :data:`MAX_RECORD_ATTEMPTS` times."""
    attempts = record.get("attempts", 0)
    attempts = attempts + 1 if isinstance(attempts, int) else 1
    return None if attempts >= MAX_RECORD_ATTEMPTS else {**record, "attempts": attempts}


def requeue_records(path: Path, records: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        for record in records:
            f.write(json.dumps(record, separators=(",", ":")) + "\n")


@dataclass(frozen=True, slots=True)
class QueuedRecord:
    record: dict
    end: int
    claim: Path


def _parse(line: bytes) -> dict:
    try:
        record = json.loads(line)
    except json.JSONDecodeError:
        return {}
    return record if isinstance(record, dict) else {}


@dataclass(frozen=True, slots=True)
class QueueStatus:
    depth: int
    oldest_ts: float | None
    cursor: int


def slack_seconds(stamp: object) -> float | None:
    return (ts_seconds(stamp) or None) if isinstance(stamp, str) else None


def _event_seconds(record: dict) -> float | None:
    event = record.get("event")
    return slack_seconds(event.get("ts") if isinstance(event, dict) else None)


def _read(path: Path) -> bytes:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return b""


@dataclass(frozen=True, slots=True)
class QueueSlice:
    queue: "SlicedQueue"
    claim: Path | None
    limit: int
    deadline: float | None = None

    def __iter__(self) -> Iterator[QueuedRecord]:
        if self.claim is None:
            return
        with self.claim.open("rb") as stream:
            offset = self.queue.offset(self.claim)
            stream.seek(offset)
            for _ in range(self.limit):
                if self.deadline is not None and monotonic() + RECORD_RESERVE_SECONDS > self.deadline:
                    return
                if not (line := stream.readline()):
                    self.queue.finish(self.claim)
                    return
                offset += len(line)
                yield QueuedRecord(_parse(line), offset, self.claim)


@dataclass(frozen=True, slots=True)
class SlicedQueue:
    path: Path

    @property
    def cursor_path(self) -> Path:
        return self.path.with_suffix(".cursor")

    @contextmanager
    def slice(self, limit: int, *, deadline: float | None = None) -> Generator[QueueSlice]:
        if not self._has_work():
            yield QueueSlice(self, None, limit)
            return
        with self.path.with_suffix(".lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield QueueSlice(self, None, limit)
                return
            yield QueueSlice(self, self._claim(), limit, deadline)

    def advance(self, entry: QueuedRecord) -> None:
        if entry.end >= entry.claim.stat().st_size:
            self.finish(entry.claim)
            return
        pending = self.cursor_path.with_suffix(".tmp")
        pending.write_text(json.dumps({"claim": entry.claim.name, "offset": entry.end}), encoding="utf-8")
        pending.replace(self.cursor_path)

    def requeue(self, record: dict) -> None:
        requeue_records(self.path, [record])

    def finish(self, claim: Path) -> None:
        claim.unlink(missing_ok=True)
        self.cursor_path.unlink(missing_ok=True)

    def offset(self, claim: Path) -> int:
        try:
            state = json.loads(self.cursor_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return 0
        if not isinstance(state, dict) or state.get("claim") != claim.name:
            return 0
        return state["offset"] if isinstance(state.get("offset"), int) else 0

    def for_overlay(self, overlay: str) -> "SlicedQueue":
        """The queue holding *overlay*'s records, once every record waiting in this one is moved to its owner's.

        An untagged record goes to the caller's overlay. A crash mid-move moves the file again, so a record may be
        queued twice; recording one is idempotent.
        """
        if not overlay:
            return self
        draining = self.path.with_suffix(".draining")
        if draining.is_file() or self.path.is_file():
            with self.path.with_suffix(".route.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                self._route(draining, overlay)
        return SlicedQueue(self._inbox_path(overlay))

    def _route(self, draining: Path, overlay: str) -> None:
        for _ in range(2):
            if not draining.is_file():
                try:
                    self.path.rename(draining)
                except FileNotFoundError:
                    return
            by_owner: dict[str, list[dict]] = {}
            for line in _read(draining).splitlines():
                if record := _parse(line):
                    by_owner.setdefault(record.get("overlay") or overlay, []).append(record)
            for owner, records in by_owner.items():
                requeue_records(self._inbox_path(owner), records)
            draining.unlink(missing_ok=True)

    def _inbox_path(self, overlay: str) -> Path:
        return self.path.with_name(f"{self.path.stem}.{overlay}{self.path.suffix}")

    def _inboxes(self) -> list["SlicedQueue"]:
        stem, directory = self.path.stem, self.path.parent
        live = {path.name for path in directory.glob(f"{stem}.*{self.path.suffix}")}
        claimed = {
            path.name.rsplit(".", 2)[0] + self.path.suffix for path in directory.glob(f"{stem}.*.{_CLAIM_ID}.claimed")
        }
        return [SlicedQueue(directory / name) for name in sorted(live | claimed)]

    def status(self) -> QueueStatus:
        queues = [self, *self._inboxes()]
        records = [record for queue in queues for record in queue.unread_records()]
        stamps = [stamp for record in records if (stamp := _event_seconds(record)) is not None]
        cursor = sum(queue.held_offset for queue in queues)
        return QueueStatus(depth=len(records), oldest_ts=min(stamps, default=None), cursor=cursor)

    @property
    def held_offset(self) -> int:
        held = self._held()
        return self.offset(held) if held is not None else 0

    def unread_records(self) -> list[dict]:
        held = self._held()
        unread = _read(held)[self.held_offset :] if held is not None else b""
        waiting = b"".join(_read(path) for path in (self.path.with_suffix(".draining"), self.path))
        return [record for line in (unread + waiting).splitlines() if (record := _parse(line))]

    def _has_work(self) -> bool:
        return self.path.is_file() or self.path.with_suffix(".draining").is_file() or self._held() is not None

    def _held(self) -> Path | None:
        return next(iter(sorted(self.path.parent.glob(f"{self.path.stem}.{_CLAIM_ID}.claimed"))), None)

    def _claim(self) -> Path | None:
        if (held := self._held()) is not None:
            return held
        for source in (self.path.with_suffix(".draining"), self.path):
            claim = self.path.with_name(f"{self.path.stem}.{uuid.uuid4().hex}.claimed")
            try:
                source.rename(claim)
            except FileNotFoundError:
                continue
            return claim
        return None

"""The on-disk capture history for Notion pages.

One directory per page: an ``index.json`` listing every observation in capture
order, and a ``bodies/`` tree holding each distinct body once, keyed by the
sha256 of its own text. Re-capturing an unchanged page therefore appends an
observation and writes no body — the history records that the page was *looked
at* again without inventing a change point.

Two questions this store is built to answer, and one it is built to answer
LATER: "what did this page say at time T?" (the diff's BEFORE side), "when did
its content last actually change?" (the hash runs below), and — for the
single-source-of-truth rule that a cached spec must be re-fetched before use —
"how old is the newest capture of this page?", which :meth:`newest` already
returns with its timestamp and content hash.

The root is deliberately NOT :func:`teatree.paths.data_dir_root`, which isolates
per checkout: a capture history is a fact about a Notion page, not about the
worktree that happened to run the capture.
"""

import fcntl
import hashlib
import json
import os
import re
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal, TypedDict, cast

from teatree.utils.durable_file import write_durably

#: Which renderer produced a body. Bodies from different renderers are not
#: comparable — the same page renders its tables as ``<tr>`` rows through the
#: interactive connector and as ``| a | b |`` through the API renderer — so the
#: diff refuses to cross sources rather than reporting the renderer as change.
type CaptureSource = Literal["api", "mcp"]

_INDEX_NAME = "index.json"
_BODIES_DIR = "bodies"
_PAGE_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_CONTENT_DIGEST = re.compile(r"[0-9a-f]{64}")


class ObservationPayload(TypedDict):
    """One observation as it is written to, and read back from, ``index.json``."""

    captured_at: str
    content_sha256: str
    source: str
    title: str
    url: str
    char_count: int
    child_page_ids: list[str]


class IndexPayload(TypedDict):
    """A page's whole capture index on disk."""

    page_id: str
    observations: list[ObservationPayload]


class SnapshotStoreError(Exception):
    """A capture-history condition an unattended caller must be able to branch on."""

    exit_code = 1


class SnapshotBodyMismatchError(SnapshotStoreError):
    """The stored bytes do not match the digest in the observation."""


class NoSnapshotsError(SnapshotStoreError):
    """Nothing has ever been captured for this page."""

    exit_code = 21


class MissingBaselineError(SnapshotStoreError):
    """Captures exist, but none of them predates the requested cutoff."""

    exit_code = 20


class SourceMismatchError(SnapshotStoreError):
    """The two sides of the requested window came from different renderers."""

    exit_code = 22


@dataclass(frozen=True, slots=True)
class Observation:
    """One moment at which a page was read, and what it said."""

    captured_at: datetime
    content_sha256: str
    source: CaptureSource
    title: str
    url: str
    char_count: int
    child_page_ids: tuple[str, ...]

    def as_dict(self) -> ObservationPayload:
        return {
            "captured_at": self.captured_at.isoformat(),
            "content_sha256": self.content_sha256,
            "source": self.source,
            "title": self.title,
            "url": self.url,
            "char_count": self.char_count,
            "child_page_ids": list(self.child_page_ids),
        }

    @classmethod
    def from_dict(cls, payload: ObservationPayload) -> "Observation":
        return cls(
            captured_at=datetime.fromisoformat(payload["captured_at"]),
            content_sha256=payload["content_sha256"],
            source=cast("CaptureSource", payload["source"]),
            title=payload["title"],
            url=payload["url"],
            char_count=payload["char_count"],
            child_page_ids=tuple(payload["child_page_ids"]),
        )


@dataclass(frozen=True, slots=True)
class Snapshot:
    """An observation resolved against its body and its unbroken run of equals."""

    page_id: str
    observation: Observation
    body: str
    unchanged_since: datetime
    confirmed_at: datetime

    @property
    def captured_at(self) -> datetime:
        return self.observation.captured_at

    @property
    def source(self) -> CaptureSource:
        return self.observation.source


@dataclass(frozen=True, slots=True)
class PendingCapture:
    """One reading of a page, on its way into the history."""

    page_id: str
    body: str
    title: str
    url: str
    source: CaptureSource
    captured_at: datetime
    child_page_ids: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class RecordOutcome:
    """What one capture did to the history."""

    page_id: str
    observation: Observation
    body_was_new: bool
    observation_was_new: bool = True


def content_hash(body: str | bytes) -> str:
    return hashlib.sha256(body.encode("utf-8") if isinstance(body, str) else body).hexdigest()


def require_page_id(page_id: str) -> str:
    if _PAGE_ID.fullmatch(page_id) is None:
        msg = f"refusing page id {page_id!r}: a capture directory is named by a lowercase dashed UUID."
        raise SnapshotStoreError(msg)
    return page_id


def default_store_root() -> Path:
    override = os.environ.get("T3_DATA_DIR")
    if override:
        return Path(override) / "notion-snapshots"
    xdg = os.environ.get("XDG_DATA_HOME")
    base = Path(xdg) if xdg else Path.home() / ".local" / "share"
    return base / "teatree" / "notion-snapshots"


class SnapshotStore:
    """Append-only capture history, one directory per page id."""

    def __init__(self, root: Path) -> None:
        self.root = root

    def record(self, capture: PendingCapture) -> RecordOutcome:
        """Publish the complete body and record its observation once under a per-page lock."""
        page = self._page_dir(capture.page_id)
        page.mkdir(parents=True, exist_ok=True)
        with (page / ".record.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            return self._record_locked(capture)

    def _record_locked(self, capture: PendingCapture) -> RecordOutcome:
        digest = content_hash(capture.body)
        observation = Observation(
            captured_at=capture.captured_at,
            content_sha256=digest,
            source=capture.source,
            title=capture.title,
            url=capture.url,
            char_count=len(capture.body),
            child_page_ids=capture.child_page_ids,
        )
        held = self.observations(capture.page_id)
        is_new = observation not in held
        try:
            self.body(capture.page_id, digest)
        except (FileNotFoundError, SnapshotBodyMismatchError):
            body_path = self._body_path(capture.page_id, digest)
            body_path.parent.mkdir(exist_ok=True)
            write_durably(body_path, capture.body)
            body_was_new = True
        else:
            body_was_new = False
        if is_new:
            self._write_index(capture.page_id, [*held, observation])
        return RecordOutcome(capture.page_id, observation, body_was_new, is_new)

    def pages(self) -> list[str]:
        if not self.root.is_dir():
            return []
        return sorted(
            entry.name
            for entry in self.root.iterdir()
            if _PAGE_ID.fullmatch(entry.name) and (entry / _INDEX_NAME).is_file()
        )

    def observations(self, page_id: str) -> list[Observation]:
        """Every observation of *page_id*, oldest first."""
        index = self._index_path(page_id)
        if not index.is_file():
            return []
        payload = cast("IndexPayload", json.loads(index.read_text(encoding="utf-8")))
        recorded = [Observation.from_dict(entry) for entry in payload["observations"]]
        return sorted(recorded, key=lambda observation: observation.captured_at)

    def change_points(self, page_id: str) -> list[Observation]:
        """The observations at which the body actually differed from the one before."""
        return [observation for observation, is_change in self._runs(page_id) if is_change]

    def newest(self, page_id: str) -> Snapshot | None:
        recorded = self.observations(page_id)
        return self._resolve(page_id, recorded, len(recorded) - 1) if recorded else None

    def newest_at_or_before(self, page_id: str, when: datetime) -> Snapshot | None:
        recorded = self.observations(page_id)
        eligible = [index for index, obs in enumerate(recorded) if obs.captured_at <= when]
        return self._resolve(page_id, recorded, eligible[-1]) if eligible else None

    def oldest(self, page_id: str) -> Observation | None:
        recorded = self.observations(page_id)
        return recorded[0] if recorded else None

    def require_oldest(self, page_id: str) -> Snapshot:
        """The oldest capture held, resolved to its body — for a caller with no fallback."""
        return self._resolve(page_id, self._require_observations(page_id), 0)

    def require_newest(self, page_id: str) -> Snapshot:
        """The newest capture held, resolved to its body — for a caller with no fallback."""
        recorded = self._require_observations(page_id)
        return self._resolve(page_id, recorded, len(recorded) - 1)

    def _require_observations(self, page_id: str) -> list[Observation]:
        recorded = self.observations(page_id)
        if not recorded:
            msg = f"no captures held for page {page_id}."
            raise NoSnapshotsError(msg)
        return recorded

    def body(self, page_id: str, digest: str) -> str:
        raw = self._body_path(page_id, digest).read_bytes()
        if content_hash(raw) != digest:
            msg = f"Capture body for page {page_id} does not match its stored digest {digest}."
            raise SnapshotBodyMismatchError(msg)
        return raw.decode("utf-8")

    def _runs(self, page_id: str) -> Iterator[tuple[Observation, bool]]:
        previous = ""
        for observation in self.observations(page_id):
            yield observation, observation.content_sha256 != previous
            previous = observation.content_sha256

    def _resolve(self, page_id: str, recorded: list[Observation], index: int) -> Snapshot:
        observation = recorded[index]
        start = index
        while start > 0 and recorded[start - 1].content_sha256 == observation.content_sha256:
            start -= 1
        end = index
        while end + 1 < len(recorded) and recorded[end + 1].content_sha256 == observation.content_sha256:
            end += 1
        return Snapshot(
            page_id=page_id,
            observation=observation,
            body=self.body(page_id, observation.content_sha256),
            unchanged_since=recorded[start].captured_at,
            confirmed_at=recorded[end].captured_at,
        )

    def _page_dir(self, page_id: str) -> Path:
        return self.root / require_page_id(page_id)

    def _index_path(self, page_id: str) -> Path:
        return self._page_dir(page_id) / _INDEX_NAME

    def _body_path(self, page_id: str, digest: str) -> Path:
        if _CONTENT_DIGEST.fullmatch(digest) is None:
            msg = f"refusing content digest {digest!r}: a body file is named by 64 lowercase hex characters."
            raise SnapshotStoreError(msg)
        return self._page_dir(page_id) / _BODIES_DIR / f"{digest}.md"

    def _write_index(self, page_id: str, observations: list[Observation]) -> None:
        index = self._index_path(page_id)
        payload: IndexPayload = {
            "page_id": page_id,
            "observations": [observation.as_dict() for observation in observations],
        }
        write_durably(index, json.dumps(payload, indent=2) + "\n")


def default_store() -> SnapshotStore:
    """The one capture history every surface reads and writes."""
    return SnapshotStore(default_store_root())

"""The writer's own record of every write, in a SQLite file on a volume only the writer mounts: the cap counts in it."""

import re
import sqlite3
import time
from collections.abc import Callable
from contextlib import closing
from dataclasses import asdict, dataclass
from itertools import starmap
from pathlib import Path

from teatree.forge_writer.limits import WriteLimits

RUN_ID_LIMIT = 200
RECORDED = "recorded"
COMMIT_ID = re.compile(r"[0-9a-f]{7,40}")
_HOUR_SECONDS = 3600.0
_DAY_SECONDS = 86400.0
_BUSY_TIMEOUT_SECONDS = 30.0
_ABANDONED_AFTER_SECONDS = 120.0
_ADDED_COLUMNS = {
    "head_sha": "TEXT",
    "stated_reason": "TEXT",
    "origin": "TEXT",
    "written_as": "TEXT NOT NULL DEFAULT ''",
}
_IN_HOUR = (
    "SELECT COUNT(*) FROM writes WHERE project = ? AND item = ? AND at >= ? AND status NOT IN ('refused', 'recorded')"
)
_IN_DAY = "SELECT COUNT(*) FROM writes WHERE at >= ? AND status NOT IN ('refused', 'recorded')"
_LATEST = (
    "SELECT id, at, project, item, kind, run_id, status, reason, url, head_sha, stated_reason, origin, written_as FROM "
    "(SELECT * FROM writes ORDER BY id DESC LIMIT ?) ORDER BY id"
)
_UNLOGGED = (
    "SELECT id, at, project, item, kind, run_id, status, reason, url, head_sha, stated_reason, origin, written_as "
    "FROM writes WHERE logged = 0 AND "
    "(status IN ('landed', 'refused', 'unconfirmed') OR (status = 'reserved' AND at <= ?)) "
    "ORDER BY id LIMIT ?"
)
_SCHEMA = """
CREATE TABLE IF NOT EXISTS writes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at REAL NOT NULL,
    project TEXT NOT NULL,
    item TEXT NOT NULL,
    kind TEXT NOT NULL,
    run_id TEXT NOT NULL,
    status TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL DEFAULT '',
    logged INTEGER NOT NULL DEFAULT 0,
    head_sha TEXT,
    stated_reason TEXT,
    origin TEXT,
    written_as TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS writes_by_item ON writes (project, item, at);
"""


@dataclass(frozen=True, slots=True)
class Caller:
    run_id: str
    head_sha: str | None = None
    stated_reason: str | None = None
    origin: str = "writer"


@dataclass(frozen=True, slots=True)
class Reservation:
    row_id: int
    refusal: str


@dataclass(frozen=True, slots=True)
class Entry:
    id: int
    at: float
    project: str
    item: str
    kind: str
    run_id: str
    status: str
    reason: str
    url: str
    head_sha: str | None = None
    stated_reason: str | None = None
    origin: str | None = None
    written_as: str = ""

    def as_dict(self) -> dict[str, object]:
        return asdict(self)


class Ledger:
    def __init__(self, path: Path, clock: Callable[[], float] = time.time) -> None:
        self.path = path
        self._clock = clock
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as db:
            db.executescript(_SCHEMA)
            held = {column[1] for column in db.execute("PRAGMA table_info(writes)")}
            for column, definition in _ADDED_COLUMNS.items():
                if column not in held:
                    db.execute(f"ALTER TABLE writes ADD COLUMN {column} {definition}")

    def reserve(self, *, project: str, item: str, kind: str, caller: Caller, limits: WriteLimits) -> Reservation:
        now = self._clock()
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            refusal = self._refusal(db, project, item, now, limits)
            status = "refused" if refusal else "reserved"
            row_id = self._insert(db, now, (project, item, kind, status, refusal), caller)
            db.execute("COMMIT")
        return Reservation(row_id, refusal)

    def stamp(self, row_id: int, written_as: str) -> None:
        with closing(self._connect()) as db:
            db.execute("UPDATE writes SET written_as = ? WHERE id = ?", (written_as, row_id))

    def record_after(self, *, project: str, item: str, kind: str, caller: Caller, written_as: str) -> bool:
        """One ``recorded`` row for a write someone else already made; ``False`` when the item already has one."""
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            held = db.execute(
                "SELECT 1 FROM writes WHERE project = ? AND item = ? AND kind = ? AND status IN ('landed', ?)",
                (project, item, kind, RECORDED),
            ).fetchone()
            if held is None:
                row_id = self._insert(db, self._clock(), (project, item, kind, RECORDED, ""), caller)
                db.execute("UPDATE writes SET written_as = ? WHERE id = ?", (written_as, row_id))
            db.execute("COMMIT")
        return held is None

    def refuse(self, *, project: str, item: str, kind: str, caller: Caller, reason: str) -> None:
        with closing(self._connect()) as db:
            self._insert(db, self._clock(), (project, item, kind, "refused", reason), caller)

    def land(self, row_id: int, url: str, *, reason: str = "") -> None:
        self._close_out(row_id, "landed", url=url, reason=reason)

    def withhold(self, row_id: int, reason: str) -> None:
        """A reserved write that was never sent: refused, so it counts against no cap."""
        self._close_out(row_id, "refused", reason=reason)

    def fail(self, row_id: int, reason: str) -> None:
        self._close_out(row_id, "failed", reason=reason)

    def unconfirm(self, row_id: int, reason: str) -> None:
        self._close_out(row_id, "unconfirmed", reason=reason)

    def latest(self, limit: int) -> list[Entry]:
        with closing(self._connect()) as db:
            rows = db.execute(_LATEST, (limit,)).fetchall()
        return list(starmap(Entry, rows))

    def unlogged(self, limit: int) -> list[Entry]:
        with closing(self._connect()) as db:
            rows = db.execute(_UNLOGGED, (self._clock() - _ABANDONED_AFTER_SECONDS, limit)).fetchall()
        return list(starmap(Entry, rows))

    def claim_log(self, row_id: int) -> bool:
        with closing(self._connect()) as db:
            return db.execute("UPDATE writes SET logged = 1 WHERE id = ? AND logged = 0", (row_id,)).rowcount == 1

    def release_log(self, row_id: int) -> None:
        with closing(self._connect()) as db:
            db.execute("UPDATE writes SET logged = 0 WHERE id = ?", (row_id,))

    def _close_out(self, row_id: int, status: str, *, url: str = "", reason: str = "") -> None:
        with closing(self._connect()) as db:
            db.execute("UPDATE writes SET status = ?, url = ?, reason = ? WHERE id = ?", (status, url, reason, row_id))

    @staticmethod
    def _insert(db: sqlite3.Connection, now: float, columns: tuple[str, ...], caller: Caller) -> int:
        project, item, kind, status, reason = columns
        row = db.execute(
            "INSERT INTO writes (at, project, item, kind, run_id, status, reason, head_sha, stated_reason, origin) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                now,
                project,
                item,
                kind,
                caller.run_id,
                status,
                reason,
                caller.head_sha,
                caller.stated_reason,
                caller.origin,
            ),
        )
        return row.lastrowid or 0

    @staticmethod
    def _refusal(db: sqlite3.Connection, project: str, item: str, now: float, limits: WriteLimits) -> str:
        in_hour = db.execute(
            _IN_HOUR,
            (project, item, now - _HOUR_SECONDS),
        ).fetchone()[0]
        if in_hour >= limits.per_item_per_hour:
            return f"{project} {item} already took {limits.per_item_per_hour} writes in the last hour, the cap"
        in_day = db.execute(_IN_DAY, (now - _DAY_SECONDS,)).fetchone()[0]
        if in_day >= limits.per_day:
            return f"the writer already sent {limits.per_day} writes in the last day, the cap"
        return ""

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path, timeout=_BUSY_TIMEOUT_SECONDS, isolation_level=None)

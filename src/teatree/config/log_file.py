import contextlib
import logging
import time
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import override

KEEP_DAYS = 15
DAY_BUDGET_BYTES = 128 * 1024 * 1024
MARKER_ROOM_BYTES = 1024 * 1024
UTF8_MAX_BYTES_PER_CHAR = 4
# a record takes at most half the marker room, so the marker line always fits in the other half
MAX_RECORD_CHARS = MARKER_ROOM_BYTES // 2 // UTF8_MAX_BYTES_PER_CHAR
DATED_LOG_GLOB = "teatree-*.log"
LEGACY_LOG_GLOB = "teatree.log*"
BUDGET_MARKER = "log day budget reached; later lines of this day are dropped"


def ceiling_bytes(day_budget_bytes: int, keep_days: int) -> int:
    return keep_days * (day_budget_bytes + MARKER_ROOM_BYTES)


CEILING_BYTES = ceiling_bytes(DAY_BUDGET_BYTES, KEEP_DAYS)


def dated_log_day(path: Path) -> date | None:
    try:
        return date.fromisoformat(path.name.removeprefix("teatree-").removesuffix(".log"))
    except ValueError:
        return None


class UtcFormatter(logging.Formatter):
    converter = time.gmtime


class DailyLogFile(logging.FileHandler):
    def __init__(
        self, directory: str | Path, *, day_budget_bytes: int = DAY_BUDGET_BYTES, keep_days: int = KEEP_DAYS
    ) -> None:
        self._directory = Path(directory)
        self._day_budget_bytes = day_budget_bytes
        self._keep_days = keep_days
        self._day: date | None = None
        self._marked = False
        super().__init__(self._directory / "teatree.log", encoding="utf-8", delay=True)

    @override
    def format(self, record: logging.LogRecord) -> str:
        return super().format(record)[:MAX_RECORD_CHARS]

    @override
    def emit(self, record: logging.LogRecord) -> None:
        try:
            self._emit_within_budget(record)
        except OSError:
            self.handleError(record)

    def _emit_within_budget(self, record: logging.LogRecord) -> None:
        day = datetime.fromtimestamp(record.created, UTC).date()
        if self._day is None or day > self._day:
            self._switch_to(day)
        size = self._size()
        if size < self._day_budget_bytes:
            super().emit(record)
        elif not self._marked and size < self._day_budget_bytes + MARKER_ROOM_BYTES:
            self._marked = True
            super().emit(
                logging.makeLogRecord(
                    {
                        "name": __name__,
                        "levelno": logging.WARNING,
                        "levelname": "WARNING",
                        "msg": BUDGET_MARKER,
                        "created": record.created,
                        "msecs": record.msecs,
                    }
                )
            )

    def _size(self) -> int:
        with contextlib.suppress(FileNotFoundError):
            return Path(self.baseFilename).stat().st_size
        return 0

    def _switch_to(self, day: date) -> None:
        if self.stream is not None:
            self.stream.close()
            self.stream = None
        self.baseFilename = str(self._directory / f"teatree-{day.isoformat()}.log")
        self._day = day
        self._marked = False
        self._prune(day)

    def _prune(self, today: date) -> None:
        oldest_kept = today - timedelta(days=self._keep_days - 1)
        legacy_cutoff = datetime.combine(oldest_kept, datetime.min.time(), UTC).timestamp()
        for path in self._directory.glob(DATED_LOG_GLOB):
            if (day := dated_log_day(path)) is not None and day < oldest_kept:
                path.unlink(missing_ok=True)
        for path in self._directory.glob(LEGACY_LOG_GLOB):
            with contextlib.suppress(FileNotFoundError):
                if path.stat().st_mtime < legacy_cutoff:
                    path.unlink(missing_ok=True)

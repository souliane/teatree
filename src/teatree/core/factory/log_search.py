import contextlib
import heapq
import logging
import re
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from itertools import islice
from pathlib import Path
from typing import TypedDict

from django.core.exceptions import ImproperlyConfigured

from teatree import paths
from teatree.config.log_file import BUDGET_MARKER, DATED_LOG_GLOB, LEGACY_LOG_GLOB, dated_log_day
from teatree.core.factory.log_redaction import shown
from teatree.core.factory.log_sources import (
    CLOUD_LOGS,
    HIT_CHARS,
    LogHit,
    LogQuery,
    LogSource,
    SourceResult,
    SourceStatus,
)
from teatree.core.gates.privacy_gate import redact_for_local_display
from teatree.core.models.task_attempt import TaskAttempt
from teatree.core.models.usage_window_state import ADMISSION_HELD_PREFIX
from teatree.core.overlay_loader import get_overlay

logger = logging.getLogger(__name__)

MAX_LIMIT = 500
SAVED_LOGS = "saved_logs"
ADMISSION_HOLDS = "admission_holds"
MORE_THAN_THE_LIMIT = "more matches than the limit"
_RECORD = re.compile(r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3}) (\w+) (\S+) (.*)")


class SourceRowJson(TypedDict):
    source: str
    status: str
    hits: int
    detail: str


class HitRowJson(TypedDict):
    at: str
    source: str
    where: str
    text: str


class LogSearchJson(TypedDict):
    complete: bool
    sources: list[SourceRowJson]
    hits: list[HitRowJson]


@dataclass(frozen=True, slots=True)
class LogSearch:
    sources: tuple[SourceResult, ...]
    hits: tuple[LogHit, ...]

    @property
    def complete(self) -> bool:
        return all(result.status is SourceStatus.COMPLETE for result in self.sources)

    @property
    def unavailable(self) -> bool:
        return any(result.status is SourceStatus.UNAVAILABLE for result in self.sources)

    def as_json(self) -> LogSearchJson:
        return {
            "complete": self.complete,
            "sources": [
                {"source": result.source, "status": result.status, "hits": len(result.hits), "detail": result.detail}
                for result in self.sources
            ],
            "hits": [
                {
                    "at": hit.at.astimezone(UTC).isoformat(timespec="milliseconds"),
                    "source": hit.source,
                    "where": hit.where,
                    "text": hit.text,
                }
                for hit in self.hits
            ],
        }


@dataclass
class _Record:
    at: datetime
    where: str
    parts: list[str]
    size: int = 0

    def add(self, line: str) -> None:
        if self.size < HIT_CHARS:
            self.parts.append(line)
            self.size += len(line) + 1

    @property
    def text(self) -> str:
        return "\n".join(self.parts)


def _records(path: Path) -> Iterator[_Record]:
    current: _Record | None = None
    with path.open(encoding="utf-8", errors="replace") as handle:
        for raw in handle:
            line = raw.rstrip("\n")
            if (match := _RECORD.fullmatch(line)) is None:
                if current is not None:
                    current.add(line)
                continue
            if current is not None:
                yield current
            at = datetime.strptime(match[1], "%Y-%m-%d %H:%M:%S,%f").replace(tzinfo=UTC)
            current = _Record(at, match[3], [f"{match[2]} {match[4]}"])
    if current is not None:
        yield current


def _files_in_window(query: LogQuery) -> Iterator[Path]:
    first, last = query.since.astimezone(UTC).date(), query.until.astimezone(UTC).date()
    for directory in sorted(paths.DATA_DIR.glob("*/logs")):
        for path in sorted(directory.glob(DATED_LOG_GLOB)):
            if (day := dated_log_day(path)) is not None and first <= day <= last:
                yield path
        for path in sorted(directory.glob(LEGACY_LOG_GLOB)):
            with contextlib.suppress(FileNotFoundError):
                if path.stat().st_mtime >= query.since.timestamp():
                    yield path


@dataclass
class _Newest:
    limit: int
    kept: list[tuple[datetime, int, LogHit]] = field(default_factory=list)
    overflowed: bool = False
    seen: int = 0

    def keep(self, hit: LogHit) -> None:
        self.seen += 1
        heapq.heappush(self.kept, (hit.at, self.seen, hit))
        if len(self.kept) > self.limit:
            heapq.heappop(self.kept)
            self.overflowed = True

    def hits(self) -> tuple[LogHit, ...]:
        return tuple(hit for _, _, hit in sorted(self.kept, reverse=True))


class SavedLogs:
    name = SAVED_LOGS

    def search(self, query: LogQuery) -> SourceResult:
        newest = _Newest(query.limit)
        gaps: set[str] = set()
        for path in _files_in_window(query):
            try:
                for record in _records(path):
                    if record.at <= query.until and BUDGET_MARKER in record.text:
                        gaps.add(f"{path.name}: day budget reached, later lines were dropped")
                    if not query.since <= record.at <= query.until:
                        continue
                    if (hit := shown(query, LogHit(record.at, self.name, record.where, record.text))) is not None:
                        newest.keep(hit)
            except FileNotFoundError:
                continue
            except OSError as failure:
                gaps.add(f"{path.name}: {type(failure).__name__}")
        notes = [*sorted(gaps), *([MORE_THAN_THE_LIMIT] if newest.overflowed else [])]
        if gaps:
            status = SourceStatus.INCOMPLETE
        elif newest.overflowed:
            status = SourceStatus.TRUNCATED
        else:
            status = SourceStatus.COMPLETE
        return SourceResult(self.name, status, newest.hits(), "; ".join(notes))


class AdmissionHolds:
    name = ADMISSION_HOLDS

    def search(self, query: LogQuery) -> SourceResult:
        hits = tuple(islice(self._shown(query), query.limit + 1))
        overflowed = len(hits) > query.limit
        return SourceResult(
            self.name,
            SourceStatus.TRUNCATED if overflowed else SourceStatus.COMPLETE,
            hits[: query.limit],
            MORE_THAN_THE_LIMIT if overflowed else "",
        )

    def _shown(self, query: LogQuery) -> Iterator[LogHit]:
        for row in TaskAttempt.objects.admission_holds(query.since, query.until).iterator():
            held = LogHit(
                min(row.ended_at or row.started_at, query.until), self.name, f"task {row.task_id}", _hold_text(row)
            )
            if (hit := shown(query, held)) is not None:
                yield hit


def _hold_text(row: TaskAttempt) -> str:
    repeats = f" (x{row.park_observations})" if row.park_repeats else ""
    return f"held: {row.error.removeprefix(ADMISSION_HELD_PREFIX)}{repeats}"


def _unavailable(source: str, detail: str) -> SourceResult:
    return SourceResult(source, SourceStatus.UNAVAILABLE, detail=detail)


def _guarded(source: LogSource, query: LogQuery) -> SourceResult:
    try:
        return source.search(query)
    except Exception as failure:
        logger.debug("log source %s failed", source.name, exc_info=True)
        return _unavailable(source.name, type(failure).__name__)


def _cloud_result(query: LogQuery) -> SourceResult:
    try:
        history = get_overlay().config.get_log_history_source()
    except ImproperlyConfigured as failure:
        return _unavailable(CLOUD_LOGS, f"no overlay to ask: {type(failure).__name__}")
    if history is None:
        return _unavailable(CLOUD_LOGS, "this overlay has no cloud log history")
    return _guarded(history, query)


def _redacted(result: SourceResult, query: LogQuery) -> SourceResult:
    hits = tuple(hit for raw in result.hits if (hit := shown(query, raw)) is not None)
    return replace(result, hits=hits, detail=redact_for_local_display(result.detail))


def search_logs(query: LogQuery) -> LogSearch:
    results = [
        _redacted(result, query)
        for result in (
            _guarded(SavedLogs(), query),
            _guarded(AdmissionHolds(), query),
            _cloud_result(query),
        )
    ]
    merged = sorted((hit for result in results for hit in result.hits), key=lambda hit: hit.at, reverse=True)
    kept = tuple(merged[: query.limit])
    shown = Counter(hit.source for hit in kept)
    sources = tuple(
        replace(
            result,
            hits=tuple(hit for hit in kept if hit.source == result.source),
            status=SourceStatus.TRUNCATED
            if result.status is SourceStatus.COMPLETE and len(result.hits) > shown[result.source]
            else result.status,
        )
        for result in results
    )
    return LogSearch(sources, kept)

"""The ``decision`` stream: one row per closed-choice decision the decision model was asked about, no words kept."""

import datetime as dt
import logging
import re
import time
from dataclasses import asdict, dataclass
from enum import StrEnum
from pathlib import Path

from teatree.config.agent_enums import DecisionModelMode
from teatree.core.telemetry.observation_read import (
    DEFAULT_WINDOW,
    READ_LIMIT_BYTES,
    RETENTION_DAYS,
    ObservationRead,
    ReadPeriod,
    append_observation,
    observation_directory,
    observation_file,
    read_recent_observations,
)

logger = logging.getLogger(__name__)

PREFIX = "decision"
MODES = frozenset(DecisionModelMode) - {DecisionModelMode.NO}
_KIND = re.compile(r"[a-z][a-z0-9_]{0,39}")
_FINGERPRINT = re.compile(r"[0-9a-f]{16}")
_HTTP_ERROR = re.compile(r"http_\d{3}")
_FIELDS = frozenset(
    {
        "epoch",
        "kind",
        "fingerprint",
        "mode",
        "used",
        "llm_choice",
        "model_choice",
        "model_probability",
        "model_confidence",
        "input_tokens",
        "llm_ms",
        "model_ms",
        "error",
        "skipped",
        "cut",
    }
)


class Source(StrEnum):
    LLM = "llm"
    DECISION_MODEL = "decision_model"
    RULE = "rule"


_SOURCES = frozenset(Source)


class ModelError(StrEnum):
    TIMEOUT = "timeout"
    UNREACHABLE = "unreachable"
    UNREADABLE = "unreadable"
    OUTSIDE_OPTIONS = "outside_options"
    NO_KEY = "no_key"
    KEY_UNREADABLE = "key_unreadable"
    REFUSED_URL = "refused_url"
    FAILED = "failed"
    WITHHELD = "withheld"

    @staticmethod
    def http(status: int) -> str:
        return f"http_{status}"


_ERRORS = frozenset(ModelError)


@dataclass(frozen=True, slots=True)
class Comparison:
    """A choice is its 1-based position among the question's answers, 0 for unclear, ``None`` for no answer."""

    kind: str
    fingerprint: str
    mode: str
    used: Source
    llm_choice: int | None = None
    model_choice: int | None = None
    model_probability: float | None = None
    model_confidence: float | None = None
    input_tokens: int | None = None
    llm_ms: int | None = None
    model_ms: int | None = None
    error: str = ""
    skipped: bool = False
    cut: bool = False


def _optional_count(value: object) -> bool:
    return value is None or (isinstance(value, int) and not isinstance(value, bool) and value >= 0)


def _optional_share(value: object) -> bool:
    return value is None or (isinstance(value, float) and 0.0 <= value <= 1.0)


def _valid_error(value: object) -> bool:
    return isinstance(value, str) and (not value or value in _ERRORS or _HTTP_ERROR.fullmatch(value) is not None)


def valid_decision_row(row: object, *, cutoff: int, current: int) -> bool:
    if not isinstance(row, dict) or row.keys() != _FIELDS:
        return False
    epoch = row["epoch"]
    return (
        isinstance(epoch, int)
        and not isinstance(epoch, bool)
        and cutoff <= epoch <= current
        and isinstance(row["kind"], str)
        and _KIND.fullmatch(row["kind"]) is not None
        and isinstance(row["fingerprint"], str)
        and _FINGERPRINT.fullmatch(row["fingerprint"]) is not None
        and row["mode"] in MODES
        and row["used"] in _SOURCES
        and all(
            _optional_count(row[key]) for key in ("llm_choice", "model_choice", "llm_ms", "model_ms", "input_tokens")
        )
        and all(_optional_share(row[key]) for key in ("model_probability", "model_confidence"))
        and _valid_error(row["error"])
        and isinstance(row["skipped"], bool)
        and isinstance(row["cut"], bool)
    )


class DecisionLedger:
    """Appends rows to one file per day and drops the files past the retention window, once a day."""

    def __init__(self, directory: Path | None = None) -> None:
        self.directory = directory
        self._pruned_on: dt.date | None = None

    def append(self, comparison: Comparison) -> None:
        directory = self.directory or observation_directory()
        epoch = int(time.time())
        day = dt.datetime.fromtimestamp(epoch, tz=dt.UTC).date()
        row = {"epoch": epoch, **asdict(comparison)}
        if not valid_decision_row(row, cutoff=epoch, current=epoch):
            logger.warning("decision telemetry refused a row outside its schema for kind %r", comparison.kind)
            return
        try:
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            append_observation(observation_file(directory, PREFIX, day), row)
            self._prune(directory)
        except OSError:
            logger.warning("decision telemetry could not be written; the decision itself stands", exc_info=True)

    def _prune(self, directory: Path) -> None:
        today = dt.datetime.now(tz=dt.UTC).date()
        if self._pruned_on == today:
            return
        cutoff = today - dt.timedelta(days=RETENTION_DAYS)
        for path in directory.glob(f"{PREFIX}-????-??-??.jsonl"):
            try:
                if dt.date.fromisoformat(path.stem[-10:]) < cutoff:
                    path.unlink()
            except (OSError, ValueError):
                logger.warning("could not prune stale decision telemetry file %s", path)
        self._pruned_on = today


def checked_decision_observations(
    *, directory: Path | None = None, now: dt.datetime | None = None, window: dt.timedelta = DEFAULT_WINDOW
) -> ObservationRead:
    return read_recent_observations(
        directory=directory or observation_directory(),
        prefix=PREFIX,
        validator=valid_decision_row,
        period=ReadPeriod(now or dt.datetime.now(tz=dt.UTC), window),
        read_limit=READ_LIMIT_BYTES,
    )

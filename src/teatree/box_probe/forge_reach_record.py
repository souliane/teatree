"""The forge-reach record: one JSON line per probed address.

Read by the factory-health detector and ``t3 teatree box forge-reach``.
"""

import datetime as dt
import json
import os
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, replace
from enum import StrEnum
from pathlib import Path
from typing import Self

DIRECTORY_ENV = "FACTORY_FORGE_REACH_DIR"
DEFAULT_DIRECTORY = Path("/var/lib/factory-forge-reach")
FAILING_WINDOW = dt.timedelta(minutes=15)
STALE_AFTER = dt.timedelta(minutes=11)
READ_SPAN = dt.timedelta(hours=1)
FAILING_AT_LEAST = 3
UNROUTED = "unrouted"
_NOT_A_FAILURE = frozenset({"ok", UNROUTED})
_SECONDS_PER_MINUTE = 60
_FAMILY_NAMES = {"ipv4": "IPv4", "ipv6": "IPv6", "dns": "DNS"}


def configured_directory() -> Path | None:
    return Path(named) if (named := os.environ.get(DIRECTORY_ENV)) else None


def record_directory() -> Path:
    return configured_directory() or DEFAULT_DIRECTORY


def destination_key(host: str, port: int) -> str:
    return f"{host.lower()}:{port}"


def family_name(family: str) -> str:
    return _FAMILY_NAMES.get(family, family)


@dataclass(frozen=True, slots=True)
class Sample:
    at: dt.datetime
    vantage: str
    host: str
    port: int
    address: str
    family: str
    outcome: str
    errno: int | None
    connect_ms: int | None
    flows: int | None
    flows_unreadable: str | None

    @property
    def destination(self) -> str:
        return destination_key(self.host, self.port)

    @property
    def failed(self) -> bool:
        return self.outcome not in _NOT_A_FAILURE

    def to_line(self) -> str:
        return json.dumps({**asdict(self), "at": self.at.isoformat()})

    @classmethod
    def from_line(cls, line: str) -> Self:
        raw = json.loads(line)
        at = dt.datetime.fromisoformat(raw["at"])
        if at.tzinfo is None:
            msg = "a sample carries a UTC offset"
            raise ValueError(msg)
        return cls(**{**raw, "at": at})


def vantage_of(path: Path) -> str:
    return path.stem.rsplit("-", 3)[0]


def _cause(error: OSError) -> str:
    return f"{type(error).__name__}: {error}"


def _read_samples(files: list[Path], since: dt.datetime, until: dt.datetime) -> tuple[list[Sample], int]:
    samples: list[Sample] = []
    skipped = 0
    for path in files:
        if path.stem[-10:] < since.date().isoformat():
            continue
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                sample = Sample.from_line(line)
            except (ValueError, KeyError, TypeError):
                skipped += 1
                continue
            if since <= sample.at <= until:
                samples.append(sample)
    return samples, skipped


class RecordState(StrEnum):
    ABSENT = "absent"
    STALE = "stale"
    FRESH = "fresh"


@dataclass(frozen=True, slots=True)
class FailingDestination:
    destination: str
    families: tuple[str, ...]
    first: Sample
    latest: Sample
    failed: int
    total: int


@dataclass(frozen=True, slots=True)
class HourRow:
    hour: dt.datetime
    vantage: str
    destination: str
    family: str
    outcomes: tuple[tuple[str, int], ...]
    max_flows: int | None
    failed_flows: tuple[int, int] | None

    def render(self) -> str:
        counts = "  ".join(f"{outcome} {count}" for outcome, count in self.outcomes)
        flows = "" if self.max_flows is None else f"  flows<={self.max_flows}"
        if self.failed_flows is not None:
            flows += f"  at failures {self.failed_flows[0]}..{self.failed_flows[1]}"
        return f"{self.hour:%Y-%m-%d %H}:00Z  {self.vantage}  {self.destination}  {self.family}  {counts}{flows}"


@dataclass(frozen=True, slots=True)
class ForgeReachRecord:
    directory: Path
    state: RecordState
    samples: tuple[Sample, ...]
    skipped_lines: int
    problem: str
    newest: dt.datetime | None
    span: dt.timedelta
    silent: tuple[tuple[str, dt.datetime | None], ...]
    #: Vantages with a file but no sample in the read: silent at every instant of it.
    unsampled: tuple[str, ...] = ()

    @classmethod
    def read(cls, now: dt.datetime, *, span: dt.timedelta = READ_SPAN, directory: Path | None = None) -> Self:
        directory = directory or configured_directory()
        if directory is None:
            return cls(DEFAULT_DIRECTORY, RecordState.ABSENT, (), 0, "", None, span, ())
        try:
            files = sorted(path for path in directory.iterdir() if path.suffix == ".jsonl")
            if not files:
                return cls._without_files(directory, now, span)
            samples, skipped = _read_samples(files, now - span, now)
        except FileNotFoundError:
            return cls(directory, RecordState.ABSENT, (), 0, "", None, span, ())
        except OSError as error:
            return cls(directory, RecordState.STALE, (), 0, f"unreadable ({_cause(error)})", None, span, ())
        unsampled = {vantage_of(path) for path in files} - {sample.vantage for sample in samples}
        record = cls(directory, RecordState.FRESH, (), skipped, "", None, span, (), tuple(sorted(unsampled)))
        return record._with_samples(now, tuple(samples))

    def as_of(self, at: dt.datetime) -> Self:
        if self.state is RecordState.ABSENT or self.problem:
            return self
        return self._with_samples(at, tuple(sample for sample in self.samples if sample.at <= at))

    def _with_samples(self, at: dt.datetime, samples: tuple[Sample, ...]) -> Self:
        newest: dict[str, dt.datetime] = {}
        for sample in samples:
            newest[sample.vantage] = max(sample.at, newest.get(sample.vantage, sample.at))
        silent = tuple(
            sorted(
                (vantage, newest.get(vantage))
                for vantage in newest.keys() | set(self.unsampled)
                if vantage not in newest or at - newest[vantage] > STALE_AFTER
            )
        )
        state = RecordState.STALE if silent else RecordState.FRESH
        return replace(self, state=state, samples=samples, newest=max(newest.values(), default=None), silent=silent)

    @classmethod
    def _without_files(cls, directory: Path, now: dt.datetime, span: dt.timedelta) -> Self:
        minutes = int((now.timestamp() - directory.stat().st_mtime) // _SECONDS_PER_MINUTE)
        if minutes * _SECONDS_PER_MINUTE <= STALE_AFTER.total_seconds():
            return cls(directory, RecordState.ABSENT, (), 0, "", None, span, ())
        problem = f"no sample has been written in the {minutes} minutes since the directory was made"
        return cls(directory, RecordState.STALE, (), 0, problem, None, span, ())

    def age_minutes(self, now: dt.datetime) -> int | None:
        return None if self.newest is None else int((now - self.newest).total_seconds() // _SECONDS_PER_MINUTE)

    def describe_age(self, now: dt.datetime) -> str:
        if self.problem:
            return self.problem
        if not self.silent:
            return f"newest sample is {self.age_minutes(now)} minutes old"
        return "; ".join(f"{vantage}: {self._age_of(newest, now)}" for vantage, newest in self.silent)

    def _age_of(self, newest: dt.datetime | None, now: dt.datetime) -> str:
        if newest is None:
            return f"no sample in the last {int(self.span.total_seconds() // _SECONDS_PER_MINUTE)} minutes"
        return f"newest sample is {int((now - newest).total_seconds() // _SECONDS_PER_MINUTE)} minutes old"

    def report(self, now: dt.datetime) -> list[str]:
        head = f"forge-reach record {self.directory}: {self.state}"
        if self.state is RecordState.ABSENT:
            return [f"{head} (no probe has written here)"]
        skipped = [f"{self.skipped_lines} unusable lines skipped"] if self.skipped_lines else []
        return [f"{head}, {self.describe_age(now)}", *skipped, *(row.render() for row in self.hourly())]

    def failing(self, now: dt.datetime) -> tuple[FailingDestination, ...]:
        recent: dict[str, list[Sample]] = defaultdict(list)
        for sample in self.samples:
            if sample.at >= now - FAILING_WINDOW and sample.outcome != UNROUTED:
                recent[sample.destination].append(sample)
        found = []
        for destination, group in sorted(recent.items()):
            failed = sorted((sample for sample in group if sample.failed), key=lambda sample: sample.at)
            if len(failed) >= FAILING_AT_LEAST and now - failed[-1].at <= STALE_AFTER:
                families = tuple(sorted({sample.family for sample in failed}))
                found.append(FailingDestination(destination, families, failed[0], failed[-1], len(failed), len(group)))
        return tuple(found)

    def hourly(self) -> tuple[HourRow, ...]:
        outcomes: dict[tuple[dt.datetime, str, str, str], Counter[str]] = defaultdict(Counter)
        flows: dict[tuple[dt.datetime, str, str, str], int] = {}
        failed_flows: dict[tuple[dt.datetime, str, str, str], list[int]] = defaultdict(list)
        for sample in self.samples:
            key = (
                sample.at.replace(minute=0, second=0, microsecond=0),
                sample.vantage,
                sample.destination,
                sample.family,
            )
            outcomes[key][sample.outcome] += 1
            if sample.flows is not None:
                flows[key] = max(flows.get(key, 0), sample.flows)
                if sample.failed:
                    failed_flows[key].append(sample.flows)
        return tuple(
            HourRow(
                *key,
                tuple(sorted(counts.items(), key=lambda item: (item[0] != "ok", item[0]))),
                flows.get(key),
                (min(seen), max(seen)) if (seen := failed_flows.get(key)) else None,
            )
            for key, counts in sorted(outcomes.items())
        )

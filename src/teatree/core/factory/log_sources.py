from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Protocol

HIT_CHARS = 2000
LOOKAHEAD_CHARS = 512
CLOUD_LOGS = "cloud_logs"


class SourceStatus(StrEnum):
    COMPLETE = "complete"
    TRUNCATED = "truncated"
    INCOMPLETE = "incomplete"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True, slots=True)
class LogQuery:
    text: str
    since: datetime
    until: datetime
    limit: int


@dataclass(frozen=True, slots=True)
class LogHit:
    at: datetime
    source: str
    where: str
    text: str


@dataclass(frozen=True, slots=True)
class SourceResult:
    source: str
    status: SourceStatus
    hits: tuple[LogHit, ...] = ()
    detail: str = ""


class LogSource(Protocol):
    name: str

    def search(self, query: LogQuery) -> SourceResult: ...

import datetime as dt
import re
from dataclasses import dataclass
from typing import Self

from teatree.backends.http_retry import CONNECT_ERRORS
from teatree.box_probe.forge_reach_record import FailingDestination, ForgeReachRecord, RecordState
from teatree.types import ScannerErrorClass

CONNECT_FAULT_CLASSES = frozenset({ScannerErrorClass.NETWORK.value, *(error.__name__ for error in CONNECT_ERRORS)})
FORGE_HOST = "gitlab.com"
HTTPS_PORT = 443
_URL_HOST = re.compile(r"https?://([^/\s:'\"]+)")


@dataclass(frozen=True, slots=True)
class ForgeOutage:
    """What the connect probe confirms at an instant, and which scanner faults that explains."""

    record: ForgeReachRecord
    failing: tuple[FailingDestination, ...]

    @classmethod
    def read(cls, now: dt.datetime) -> Self:
        return cls.of(ForgeReachRecord.read(now), now)

    @classmethod
    def of(cls, record: ForgeReachRecord, at: dt.datetime) -> Self:
        record = record.as_of(at)
        return cls(record, record.failing(at) if record.state is RecordState.FRESH else ())

    def explains(self, error_class: str, detail: str) -> bool:
        failing_hosts = {item.first.host.lower() for item in self.failing if item.first.port == HTTPS_PORT}
        named_hosts = {host.lower() for host in _URL_HOST.findall(detail)} or {FORGE_HOST}
        return error_class in CONNECT_FAULT_CLASSES and named_hosts <= failing_hosts

import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from hashlib import blake2s
from threading import Lock
from time import monotonic

from django.db import DatabaseError
from django.utils import timezone

from teatree.core.models import ForgeIngestCounter

logger = logging.getLogger(__name__)

FLUSH_INTERVAL_SECONDS = 60.0


@dataclass(slots=True)
class _Buffer:
    pending: int = 0
    flushed_at: float | None = None


class IngestCounters:
    """In-process counters, written at most once per window per kind so a request flood costs one row each."""

    def __init__(self, *, now: Callable[[], float] = monotonic) -> None:
        self._now = now
        self._buffers: dict[str, _Buffer] = {}
        self._lock = Lock()

    def reset(self, *, now: Callable[[], float] = monotonic) -> None:
        with self._lock:
            self._now = now
            self._buffers = {}

    def record(self, kind: str, *, may_flush: bool = True) -> None:
        moment = self._now()
        with self._lock:
            buffer = self._buffers.setdefault(kind, _Buffer())
            buffer.pending += 1
            if not may_flush or (buffer.flushed_at is not None and moment - buffer.flushed_at < FLUSH_INTERVAL_SECONDS):
                return
            count, buffer.pending, buffer.flushed_at = buffer.pending, 0, moment
        self._flush(buffer, kind, count)

    def _flush(self, buffer: _Buffer, kind: str, count: int) -> None:
        window_start = timezone.now().replace(second=0, microsecond=0)
        try:
            ForgeIngestCounter.objects.add(window_start=window_start, kind=kind, count=count)
        except DatabaseError:
            logger.warning("ingest counter %s not written; %d kept for the next window", kind, count, exc_info=True)
            with self._lock:
                buffer.pending += count


INGEST_COUNTERS = IngestCounters()


def arrival_kind(forge: str, project_path: str) -> str:
    """One kind per forge project, hashed because a project path can outrun the 64 characters a kind has."""
    return f"{forge}:arrived:{blake2s(project_path.lower().encode(), digest_size=8).hexdigest()}"


_TRANSPORT = re.compile(r"^((?:github|gitlab):\d+):(\w+)$")
TRANSPORT_KIND_PATTERN = _TRANSPORT.pattern


def transport_kind(repo_key: str, event_name: str) -> str:
    """One kind per (repository, event type), so the transport a pair was proven on can be read back by name."""
    return f"{repo_key}:{event_name}"


def transport_pair(kind: str) -> tuple[str, str] | None:
    return (match[1], match[2]) if (match := _TRANSPORT.match(kind)) else None


def count_ingest(kind: str, *, may_flush: bool = True) -> None:
    INGEST_COUNTERS.record(kind, may_flush=may_flush)

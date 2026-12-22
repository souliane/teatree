import logging
import math
import os
import threading
import time
from collections import deque
from collections.abc import Callable

logger = logging.getLogger(__package__)

_LOG_EVERY_SECONDS = 3600.0
_SAMPLES = 1000
_QUANTILE = 0.95


class ConnectStats:
    """Counts what the pool did and says so once an hour, on the first request after the hour."""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._window_start = clock()
        self._requests = 0
        self._failed = 0
        self._new = 0
        self._reused = 0
        self._connect_seconds: deque[float] = deque(maxlen=_SAMPLES)

    def request(self) -> None:
        with self._lock:
            self._requests += 1

    def connected(self, seconds: float) -> None:
        with self._lock:
            self._new += 1
            self._connect_seconds.append(seconds)

    def reused(self) -> None:
        with self._lock:
            self._reused += 1

    def connect_failed(self) -> None:
        with self._lock:
            self._failed += 1

    def log_if_due(self) -> None:
        with self._lock:
            now = self._clock()
            if now - self._window_start < _LOG_EVERY_SECONDS:
                return
            new = self._new
            ordered = sorted(self._connect_seconds)
            p95 = f"{round(ordered[math.ceil(_QUANTILE * len(ordered)) - 1] * 1000)}" if new else "n/a"
            line = (self._requests, new, self._reused, self._failed, p95)
            self._window_start = now
            self._requests = self._failed = self._new = self._reused = 0
            self._connect_seconds.clear()
        logger.info(
            "forge pool last hour: pid=%d requests=%d new_connects=%d reused=%d failed_connects=%d connect_p95_ms=%s",
            os.getpid(),
            *line,
        )

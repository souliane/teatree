import threading
import time
from collections import deque
from collections.abc import Callable, Generator
from contextlib import contextmanager

import httpcore

MAX_CONCURRENT_CONNECTS = 2
MAX_CONNECTS_PER_MINUTE = 12
_WINDOW_SECONDS = 60.0
_POLL_SECONDS = 0.05


class SlotRefused(httpcore.ConnectTimeout):
    pass


class ConnectAdmission:
    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        concurrent: int = MAX_CONCURRENT_CONNECTS,
        per_minute: int = MAX_CONNECTS_PER_MINUTE,
    ) -> None:
        self._clock = clock
        self._sleep = sleep
        self._concurrent = concurrent
        self._per_minute = per_minute
        self._lock = threading.Lock()
        self._active = 0
        self._starts: deque[float] = deque()

    @contextmanager
    def slot(self, *, wait_seconds: float) -> Generator[None]:
        self._acquire(wait_seconds)
        try:
            yield
        finally:
            with self._lock:
                self._active -= 1

    def _acquire(self, wait_seconds: float) -> None:
        deadline = self._clock() + wait_seconds
        while True:
            now = self._clock()
            with self._lock:
                while self._starts and now - self._starts[0] >= _WINDOW_SECONDS:
                    self._starts.popleft()
                if self._active < self._concurrent and len(self._starts) < self._per_minute:
                    self._active += 1
                    self._starts.append(now)
                    return
                cap = (
                    f"{self._concurrent} at once"
                    if self._active >= self._concurrent
                    else f"{self._per_minute} a minute"
                )
            if now >= deadline:
                msg = f"no connect slot free within {wait_seconds:g} s, the cap is {cap}"
                raise SlotRefused(msg)
            self._sleep(min(_POLL_SECONDS, deadline - now))

import time
from collections.abc import Callable, Generator
from contextlib import contextmanager
from contextvars import ContextVar

_SCAN_DEADLINE: ContextVar[float | None] = ContextVar("scan_deadline", default=None)
#: Room left for the step in hand, so a scanner returns what it found before the scan phase stops waiting.
SCAN_DEADLINE_MARGIN_SECONDS = 10.0


@contextmanager
def scanner_deadline(deadline: float | None) -> Generator[None]:
    token = _SCAN_DEADLINE.set(deadline)
    try:
        yield
    finally:
        _SCAN_DEADLINE.reset(token)


def current_scan_deadline() -> float | None:
    return _SCAN_DEADLINE.get()


def scan_deadline_near(clock: Callable[[], float] = time.monotonic, *, reserve: float = 0.0) -> bool:
    """Whether the margin, plus *reserve* seconds for a step the caller knows can run that long, is all that is left."""
    deadline = current_scan_deadline()
    return deadline is not None and clock() >= deadline - SCAN_DEADLINE_MARGIN_SECONDS - reserve

"""The one work budget of a deadlined tick: every pass clips to it and returns before the deadline kill."""

import os
import time
from collections.abc import Iterator
from contextlib import contextmanager

from teatree.loop.scanners.scan_deadline import current_scan_deadline, scanner_deadline

TICK_BUDGET_ENV = "FACTORY_LOOPS_TICK_WORK_UNTIL"
#: The share of a tick's deadline its passes may spend; the rest covers render and exit.
TICK_WORK_FRACTION = 0.8


def tick_budget_env(deadline: float) -> dict[str, str]:
    return {TICK_BUDGET_ENV: f"{time.time() + deadline * TICK_WORK_FRACTION:.3f}"}


def remaining_tick_seconds() -> float | None:
    """Seconds of work left in this tick, or ``None`` outside a deadlined tick subprocess."""
    until = os.environ.get(TICK_BUDGET_ENV)
    return max(0.0, float(until) - time.time()) if until else None


def clip_to_tick_budget(seconds: float) -> float:
    remaining = remaining_tick_seconds()
    return seconds if remaining is None else min(seconds, remaining)


def pass_budget_seconds(requested: object, *, ceiling: float) -> float:
    """One pass's budget: its *ceiling*, a smaller *requested* value, and never more than the tick has left."""
    own = min(float(requested), ceiling) if isinstance(requested, int | float) else ceiling
    return clip_to_tick_budget(own)


@contextmanager
def bounded_pass(ceiling: float) -> Iterator[None]:
    """A pass that ends at *ceiling* seconds, at the end of the tick budget, or with an enclosing pass."""
    until = time.monotonic() + pass_budget_seconds(None, ceiling=ceiling)
    enclosing = current_scan_deadline()
    with scanner_deadline(until if enclosing is None else min(until, enclosing)):
        yield


def pass_spent() -> bool:
    """Whether the enclosing bounded pass has run out; never outside one, so an unbounded run walks everything."""
    until = current_scan_deadline()
    return until is not None and time.monotonic() >= until

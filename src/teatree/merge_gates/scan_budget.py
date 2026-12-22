"""Run a scan's work items while its deadline leaves room for the slowest one; the rest wait for the next tick."""

import time
from collections.abc import Callable
from typing import Protocol

from teatree.loop.scanners.base import ScanSignal
from teatree.merge_gates.followup_signal import at_head, followup_signal


class _HeadWork(Protocol):
    @property
    def head(self) -> str: ...


def within_budget[T: _HeadWork, R](
    work: list[tuple[str, T]], deadline: float | None, step: Callable[[str, T], R | None]
) -> list[tuple[str, R | ScanSignal]]:
    done: list[tuple[str, R | ScanSignal]] = []
    slowest = 0.0
    for url, item in work:
        if deadline is not None and deadline - time.monotonic() <= slowest:
            detail = "its work was left for the next tick: the scan budget is spent"
            done.append((url, at_head(followup_signal("scan_budget_spent", url, detail), item.head)))
            continue
        started = time.monotonic()
        if (outcome := step(url, item)) is not None:
            done.append((url, outcome))
        slowest = max(slowest, time.monotonic() - started)
    return done

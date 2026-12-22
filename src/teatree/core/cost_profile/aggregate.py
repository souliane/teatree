"""The usage distribution of a group of real dispatch attempts.

``teatree_taskattempt`` also holds park-audit rows, which record no model, tokens or cost. :class:`AttemptRecord`
is the shape of a real dispatch only; the caller filters.

Median and p95 are both reported: a change shows up in the tail before it shows up in the middle.
"""

import math
from collections.abc import Iterable
from dataclasses import dataclass

_MEDIAN = 0.5
_P95 = 0.95


def percentile(values: Iterable[float], fraction: float) -> float:
    """Nearest-rank percentile — an observation, never an interpolated invention.

    Interpolation would report a figure no attempt actually recorded, which on a
    3-attempt phase group is most of the signal. Nearest-rank keeps every
    reported number a real measurement.
    """
    ordered = sorted(values)
    if not ordered:
        msg = "percentile of an empty sample is undefined"
        raise ValueError(msg)
    rank = math.ceil(fraction * len(ordered))
    return float(ordered[max(rank, 1) - 1])


@dataclass(frozen=True, slots=True)
class AttemptRecord:
    """One real agent dispatch, as the cost profile reads it."""

    phase: str
    model: str
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_write_tokens: int
    num_turns: int
    cost_usd: float

    @property
    def billed_input_tokens(self) -> int:
        """Prompt plus both cache dimensions — everything charged on the input side."""
        return self.input_tokens + self.cache_read_tokens + self.cache_write_tokens


@dataclass(frozen=True, slots=True)
class UsageStats:
    """The distribution of one group of attempts, in the four billed dimensions."""

    attempts: int
    median_output_tokens: float
    p95_output_tokens: float
    median_billed_input_tokens: float
    p95_billed_input_tokens: float
    median_num_turns: float
    p95_num_turns: float
    median_cost_usd: float
    p95_cost_usd: float
    total_cost_usd: float


def usage_stats(records: list[AttemptRecord]) -> UsageStats:
    outputs = [float(r.output_tokens) for r in records]
    billed = [float(r.billed_input_tokens) for r in records]
    turns = [float(r.num_turns) for r in records]
    costs = [r.cost_usd for r in records]
    return UsageStats(
        attempts=len(records),
        median_output_tokens=percentile(outputs, _MEDIAN),
        p95_output_tokens=percentile(outputs, _P95),
        median_billed_input_tokens=percentile(billed, _MEDIAN),
        p95_billed_input_tokens=percentile(billed, _P95),
        median_num_turns=percentile(turns, _MEDIAN),
        p95_num_turns=percentile(turns, _P95),
        median_cost_usd=percentile(costs, _MEDIAN),
        p95_cost_usd=percentile(costs, _P95),
        total_cost_usd=sum(costs),
    )

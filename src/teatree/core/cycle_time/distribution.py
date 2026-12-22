"""Linearly interpolated percentiles of cycle-time samples."""

from collections.abc import Sequence


def percentile(values: Sequence[float], fraction: float) -> float:
    """Linearly interpolated percentile — defined for a single sample, unlike ``quantiles``.

    ``statistics.quantiles`` raises below two data points, and an edge the factory has
    walked once is exactly the edge worth seeing.
    """
    ordered = sorted(values)
    if not ordered:
        return 0.0
    position = fraction * (len(ordered) - 1)
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    return ordered[lower] + (ordered[upper] - ordered[lower]) * (position - lower)

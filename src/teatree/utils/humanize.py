"""Durations as a person reads them."""

_SECONDS_PER_MINUTE = 60
_MINUTES_PER_HOUR = 60


def humanize_duration(seconds: float) -> str:
    """Format seconds into a short human-readable string like '2m 30s' or '1h 15m'."""
    total = max(0, int(seconds))
    if total < _SECONDS_PER_MINUTE:
        return f"{total}s"
    minutes, secs = divmod(total, _SECONDS_PER_MINUTE)
    if minutes < _MINUTES_PER_HOUR:
        return f"{minutes}m {secs}s" if secs else f"{minutes}m"
    hours, mins = divmod(minutes, _MINUTES_PER_HOUR)
    return f"{hours}h {mins}m" if mins else f"{hours}h"

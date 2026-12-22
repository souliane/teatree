"""The badges of a merge request card, read from its stored fields so a card stored earlier gets them too.

A badge is ``{"label", "value", "tone"}`` plus an optional ``"title"``; the dashboard draws them row by row and
knows nothing of what a row means. ``tone`` is one of strong, neutral, muted, good, warn, danger.
"""

from typing import Any

from teatree.scorecard.classes import EXTERNAL, CauseClass

type Badge = dict[str, str]

_COUNTS_NEEDING_ATTENTION = (
    ("CI-red heads", "ci_red_heads"),
    ("fix rounds", "rework_rounds"),
    ("head moves after review", "head_moves_after_review"),
)


#: A span under this shows as 0.0 h with one decimal, so it reads as none whatever its hundredths.
_SHOWS_AS_ZERO_HOURS = 0.05


def _hours(label: str, hours: float, title: str = "") -> Badge:
    tone = "muted" if abs(hours) < _SHOWS_AS_ZERO_HOURS else "neutral"
    badge = {"label": label, "value": f"{hours:.1f} h", "tone": tone}
    return {**badge, "title": title} if title else badge


def _count(label: str, count: int, above_zero: str) -> Badge:
    return {"label": label, "value": str(count), "tone": above_zero if count else "good"}


def _cleared(hours: float | None) -> Badge:
    if hours is None:
        return {"label": "cleared to merged", "value": "n/a", "tone": "muted", "title": "merged outside the keystone"}
    return _hours("cleared to merged", hours)


def mr_badges(stored: dict[str, Any]) -> list[list[Badge]]:
    """Three rows from the fields a stored card holds: the headline, the time buckets, then the counts.

    A person doing the factory's own work (a keystone touch, a chain artifact by hand) is a danger above zero;
    the other counts are a warning.
    """
    hours: dict[str, float] = stored["hours"]
    external = sum(hours[cause.value] for cause in EXTERNAL)
    headline = [{"label": "push to merge", "value": f"{stored['push_to_merge_hours']:.1f} h", "tone": "strong"}]
    times = [
        _hours("factory", hours[CauseClass.FACTORY.value]),
        _hours("own infra", hours[CauseClass.OWN_INFRA.value]),
        _hours("review wait", hours[CauseClass.EXTERNAL_REVIEW.value]),
        _hours("external", external, "owner, review and outage waits together"),
        _hours("unclassified", hours[CauseClass.UNCLASSIFIED.value]),
    ]
    counts = [_count(label, stored[key], "warn") for label, key in _COUNTS_NEEDING_ATTENTION]
    counts.extend(
        (
            _cleared(stored["cleared_to_merged_hours"]),
            _count("keystone human touches", stored["keystone_human_touches"], "danger"),
            _count("chain artifacts by hand", len(stored["chain_by_hand"]), "danger"),
        )
    )
    return [headline, times, counts]

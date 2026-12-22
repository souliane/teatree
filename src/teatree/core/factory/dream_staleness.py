"""Whether an ADMITTED dream consolidation pass has fallen behind.

``t3 doctor check``'s ``_check_dream_staleness`` asks the marker alone, which is right for
a human-invoked advisory: the operator is standing there, and a note about a loop they
turned off costs them one glance. The always-on chip is the opposite surface — it pages
nobody's attention on purpose, so a signal it raises has to be one somebody must act on.

``dream`` is admitted by ``present`` and masked off under the ``token-outage`` and
``off`` presets, so the marker read ALONE reddens every fresh box permanently, and turns a
holiday on the ``off`` preset into a CRITICAL after six days. Suppression is therefore what
moving the read onto that surface costs, and the verdict it suppresses on is the SAME one
``t3 dream tick`` gates its own fire on (``commands/dream.py``) — a chip naming a different
set of deliberate arms than the verdict does is what this module prevents.

Bootstrap is excluded the way
:meth:`~teatree.core.models.dream_run_marker.DreamRunMarkerManager.is_critically_stale`
excludes it rather than the way ``is_stale`` does: with no successful pass there is no
baseline to regress from, and a fresh install must not redden.

Separated from :mod:`teatree.core.factory.operational_health` the way ``reclaim_is_stalled``
and ``stranded_ticket_count`` are — the aggregator owns folding signals into a verdict, the
predicate owns what "fallen behind" means. A read this predicate cannot make RAISES; whether
that degrades to a blank chip or an ``unread`` source is the aggregator's decision, not one
to preempt by returning a confident "nothing wrong".
"""

import datetime as dt
from dataclasses import dataclass
from typing import cast

from teatree.core.models.consolidated_memory import ConsolidatedMemory
from teatree.core.models.dream_gap_ledger import dream_umbrella_url, umbrella_ticket
from teatree.core.models.dream_gap_types import DreamFunnelEntry
from teatree.core.models.dream_run_marker import STALE_THRESHOLD_HOURS, DreamRunMarker


@dataclass(frozen=True)
class DreamFallenBehind:
    """A dream pass that HAS succeeded before and has not for at least one window."""

    #: Past ``CRITICAL_STALE_MULTIPLE`` windows rather than merely past the first.
    critical: bool
    last_succeeded_at: dt.datetime


def dream_fallen_behind(now: dt.datetime) -> DreamFallenBehind | None:
    """The reportable stall, or ``None`` for the three states nobody must act on.

    ``None`` covers a deliberate off (the enable verdict refuses ``dream``), bootstrap
    (no marker, or one that has never succeeded), and a pass that ran inside the window.
    """
    from teatree.loops.enable_verdict import loop_admits

    if not loop_admits(DreamRunMarker.NAME, now):
        return None
    marker = DreamRunMarker.objects.filter(name=DreamRunMarker.NAME).first()
    if marker is None or marker.last_succeeded_at is None:
        return None
    if not DreamRunMarker.objects.is_stale(now):
        return None
    return DreamFallenBehind(
        critical=DreamRunMarker.objects.is_critically_stale(now),
        last_succeeded_at=marker.last_succeeded_at,
    )


@dataclass(frozen=True)
class DreamQueueBlocked:
    waiting: int
    reason: str


def dream_queue_blocked(now: dt.datetime) -> DreamQueueBlocked | None:
    """The reportable queue stop: findings wait and the queue cannot take them.

    ``None`` when nothing waits, when the dream or its promotion is deliberately off, and when a row
    resolves for the umbrella and no queueing has failed since.
    """
    from teatree.loops.enable_verdict import loop_admits

    waiting = ConsolidatedMemory.objects.needs_ticket().count()
    if not waiting or not loop_admits(DreamRunMarker.NAME, now):
        return None
    url = dream_umbrella_url()
    if not url:
        return DreamQueueBlocked(waiting, "dream_umbrella_url is blank")
    if failure := DreamRunMarker.objects.queue_failure():
        return DreamQueueBlocked(waiting, failure)
    if umbrella_ticket(url) is None:
        return DreamQueueBlocked(waiting, f"no ticket tracks the dream umbrella {url}")
    return None


def dream_candidates_aging(now: dt.datetime) -> int:
    """Memory candidates still waiting to be promoted or retired after the dream's staleness window."""
    from teatree.loops.enable_verdict import loop_admits

    if not loop_admits(DreamRunMarker.NAME, now):
        return 0
    return ConsolidatedMemory.objects.aging(now - dt.timedelta(hours=STALE_THRESHOLD_HOURS)).count()


def dream_silence_line(now: dt.datetime) -> str:
    """One loud sentence when the funnel's last pass is older than the staleness window, else ``""``.

    Reads the same per-day funnel ``t3 dream funnel`` prints. Silent under the same deliberate-off verdict and, like
    bootstrap for :func:`dream_fallen_behind`, when the funnel holds no pass to measure from.
    """
    from teatree.loops.enable_verdict import loop_admits

    if not loop_admits(DreamRunMarker.NAME, now):
        return ""
    entries = daily_funnel(dream_umbrella_url())
    if not entries:
        return ""
    last = dt.datetime.fromisoformat(entries[-1]["at"])
    hours = int((now - last).total_seconds() // 3600)
    return f"The dream did not run for {hours} hours." if hours >= STALE_THRESHOLD_HOURS else ""


def daily_funnel(umbrella_url: str) -> list[DreamFunnelEntry]:
    umbrella = umbrella_ticket(umbrella_url)
    if umbrella is None:
        return []
    by_day: dict[str, DreamFunnelEntry] = {}
    for entry in (umbrella.extra or {}).get("dream_funnel") or []:
        if isinstance(entry, dict) and isinstance(entry.get("at"), str):
            day = entry["at"][:10]
            prior = by_day.get(day)
            if prior is None or entry["at"] > prior["at"]:
                by_day[day] = cast("DreamFunnelEntry", entry)
    return [by_day[day] for day in sorted(by_day)]

"""The `/dash/cycle-time/` read model: where the time of the last merged pull requests went, and pull request ages.

Nothing is computed here — this module positions figures the core layer (:mod:`teatree.core.cycle_time`) produced.
"""

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from django.utils import timezone

from teatree.core.cycle_time import (
    WAIT_CAUSES,
    WAIT_LABELS,
    MergeWaitBreakdown,
    build_merge_wait_breakdowns,
    merged_pull_request_seconds,
    open_pull_requests,
    percentile,
    phase_gap_seconds,
)
from teatree.core.factory.factory_signal_queries import OPEN_PR_RED_HOURS
from teatree.core.modelkit.ticket_card_title import TITLE_KEYS, shown_ticket_title
from teatree.core.models.ticket import Ticket
from teatree.utils.humanize import humanize_duration

DEFAULT_WINDOW_DAYS = 7
MAX_WINDOW_DAYS = 90
OFFERED_WINDOWS = (7, 30, 90)
_WORKING = "Agents working"

#: A stored badge's tone word, read as an ac-ui tone; anything else is neutral.
BADGE_TONES = {
    "strong": "neutral",
    "neutral": "neutral",
    "muted": "neutral",
    "good": "ok",
    "warn": "warn",
    "danger": "danger",
}


@dataclass(frozen=True, slots=True)
class ScorecardBadge:
    """One measure of a stored scorecard, drawn as a badge; the overlay that stored it names what it means."""

    label: str
    value: str
    tone: str
    title: str = ""


@dataclass(frozen=True, slots=True)
class StoredScorecard:
    line: str
    badges: tuple[tuple[ScorecardBadge, ...], ...] = ()


@dataclass(frozen=True, slots=True)
class MergeWaitRow:
    number: str
    title: str
    pr_url: str
    elapsed: str
    time_split: tuple[tuple[str, str], ...]
    longest_wait: str
    longest_wait_duration: str
    longest_wait_start: datetime | None
    hand_cancels: int
    inferred_hand_tasks: int
    measured: bool
    parks_retained: bool
    scorecard: str = ""
    scorecard_badges: tuple[tuple[ScorecardBadge, ...], ...] = ()

    @property
    def elapsed_note(self) -> str:
        return f"took {self.elapsed}" if self.measured else "not measured"

    @property
    def measured_split(self) -> tuple[tuple[str, str], ...]:
        """What the time went into; nothing for an unmeasured merge."""
        return self.time_split if self.measured else ()


@dataclass(frozen=True, slots=True)
class MergeSummary:
    """What the last merged pull requests cost; a figure nothing measured yet is empty, and a page leaves it out."""

    merged_count: int
    working_share: str
    top_wait: str
    interventions_per_merge: str
    inferred_hand_tasks_per_merge: str


@dataclass(frozen=True, slots=True)
class OpenPullRequestRow:
    url: str
    age: str
    stale: bool


@dataclass(frozen=True, slots=True)
class CycleTimeView:
    window_days: int
    since: datetime
    merge_rows: tuple[MergeWaitRow, ...]
    merge_summary: MergeSummary
    pr_median: str
    pr_merged_count: int
    phase_gap_median: str
    phase_gap_max: str
    phase_gap_count: int
    open_prs: tuple[OpenPullRequestRow, ...]
    open_pr_red_hours: float
    #: What the time of every measured merge went into, in hours, the working time first.
    hours_by_part: tuple[tuple[str, float], ...] = ()

    @property
    def headline(self) -> str:
        if not self.pr_merged_count:
            return "How long work takes"
        return f"Half of the pull requests are merged within {self.pr_median}"

    @property
    def has_figures(self) -> bool:
        return bool(self.pr_median or self.merge_summary.working_share or self.phase_gap_median)

    @property
    def merged_note(self) -> str:
        days = "day" if self.window_days == 1 else f"{self.window_days} days"
        return f"{self.pr_merged_count} merged in the last {days}"

    @property
    def gap_note(self) -> str:
        return f"half are shorter; the longest was {self.phase_gap_max}" if self.phase_gap_count else ""

    @property
    def windows(self) -> tuple[tuple[int, bool], ...]:
        """The windows offered, in days, and which one is shown; one the address names itself is offered too."""
        return tuple((days, days == self.window_days) for days in sorted({*OFFERED_WINDOWS, self.window_days}))


def clamp_window_days(raw: str) -> int:
    """The requested window, or the default for anything unreadable or out of range."""
    try:
        requested = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_WINDOW_DAYS
    return min(max(requested, 1), MAX_WINDOW_DAYS)


def _badge(item: object) -> ScorecardBadge | None:
    if not isinstance(item, dict) or "label" not in item or "value" not in item:
        return None
    tone = item.get("tone")
    return ScorecardBadge(
        label=str(item["label"]),
        value=str(item["value"]),
        tone=BADGE_TONES.get(tone, "neutral") if isinstance(tone, str) else "neutral",
        title=str(item.get("title") or ""),
    )


def _badge_rows(stored: object) -> tuple[tuple[ScorecardBadge, ...], ...]:
    """The rows of badges a stored scorecard carries; anything that is not rows of labelled values is skipped."""
    rows = (
        tuple(badge for item in row if (badge := _badge(item)) is not None)
        for row in (stored if isinstance(stored, list) else ())
        if isinstance(row, list)
    )
    return tuple(row for row in rows if row)


@dataclass(slots=True)
class _MergedTickets:
    """What the merged tickets themselves record: each one's title, and the scorecard stored per pull request."""

    titles: dict[int, tuple[str, object]] = field(default_factory=dict)
    scorecards: dict[tuple[int, str], StoredScorecard] = field(default_factory=dict)

    def title(self, row: MergeWaitBreakdown) -> str:
        description, extra = self.titles.get(row.ticket_id, ("", None))
        return shown_ticket_title(description, extra, url=row.pr_url)


def _merged_tickets(ticket_ids: Iterable[int]) -> _MergedTickets:
    """Read in one query; the page shows a stored scorecard and never recomputes it."""
    read = _MergedTickets()
    rows = Ticket.objects.filter(pk__in=list(ticket_ids)).values_list("pk", "short_description", "extra")
    for ticket_id, description, extra in rows:
        read.titles[ticket_id] = (description, {key: (extra or {}).get(key) for key in TITLE_KEYS})
        for url, card in ((extra or {}).get("mr_scorecards") or {}).items():
            if not isinstance(card, dict):
                continue
            badges = _badge_rows(card.get("badges"))
            if card.get("line") or badges:
                read.scorecards[ticket_id, url] = StoredScorecard(line=str(card.get("line") or ""), badges=badges)
    return read


def build_cycle_time_view(*, window_days: int = DEFAULT_WINDOW_DAYS) -> CycleTimeView:
    now = timezone.now()
    since = now - timedelta(days=window_days)
    merged = merged_pull_request_seconds(since=since, until=now)
    phase_gaps = phase_gap_seconds(since=since, until=now)
    open_rows = open_pull_requests(now=now)
    merges = build_merge_wait_breakdowns()
    tickets = _merged_tickets(row.ticket_id for row in merges)
    return CycleTimeView(
        window_days=window_days,
        since=since,
        merge_rows=tuple(
            _merge_wait_row(
                row, tickets.scorecards.get((row.ticket_id, row.pr_url), StoredScorecard(line="")), tickets.title(row)
            )
            for row in merges
        ),
        hours_by_part=_hours_by_part(merges),
        merge_summary=build_merge_summary(merges),
        pr_median=humanize_duration(percentile(merged, 0.5)) if merged else "",
        pr_merged_count=len(merged),
        phase_gap_median=humanize_duration(percentile(phase_gaps, 0.5)) if phase_gaps else "",
        phase_gap_max=humanize_duration(max(phase_gaps)) if phase_gaps else "",
        phase_gap_count=len(phase_gaps),
        open_pr_red_hours=OPEN_PR_RED_HOURS,
        open_prs=tuple(
            OpenPullRequestRow(
                url=row.url,
                age=humanize_duration(row.age_seconds) if row.age_seconds is not None else "Age not known",
                stale=row.age_seconds is not None and row.age_seconds >= OPEN_PR_RED_HOURS * 3600,
            )
            for row in open_rows
        ),
    )


def _merge_wait_row(row: MergeWaitBreakdown, scorecard: StoredScorecard, title: str) -> MergeWaitRow:
    return MergeWaitRow(
        number=row.number,
        title=title,
        pr_url=row.pr_url,
        elapsed=humanize_duration(row.elapsed_seconds),
        time_split=_time_split(row),
        longest_wait=WAIT_LABELS[row.longest_wait.cause] if row.longest_wait else "",
        longest_wait_duration=humanize_duration(row.longest_wait.seconds) if row.longest_wait else "",
        longest_wait_start=row.longest_wait.start if row.longest_wait else None,
        hand_cancels=row.hand_cancels,
        inferred_hand_tasks=row.inferred_hand_tasks,
        measured=row.measured,
        parks_retained=row.parks_retained,
        scorecard=scorecard.line,
        scorecard_badges=scorecard.badges,
    )


def _spans(row: MergeWaitBreakdown) -> tuple[tuple[str, float], ...]:
    return (
        (_WORKING, row.work_seconds),
        *((WAIT_LABELS[cause], row.wait_seconds[cause]) for cause in WAIT_CAUSES),
    )


def _time_split(row: MergeWaitBreakdown) -> tuple[tuple[str, str], ...]:
    return tuple((label, humanize_duration(seconds)) for label, seconds in _spans(row) if seconds > 0)


def _hours_by_part(rows: Iterable[MergeWaitBreakdown]) -> tuple[tuple[str, float], ...]:
    spent: Counter[str] = Counter()
    for row in rows:
        if row.measured:
            spent.update(dict(_spans(row)))
    working = spent.pop(_WORKING, 0.0)
    waits = sorted(((seconds, label) for label, seconds in spent.items() if seconds > 0), reverse=True)
    parts = ((_WORKING, working), *((label, seconds) for seconds, label in waits))
    return tuple((label, round(seconds / 3600, 1)) for label, seconds in parts if seconds > 0)


def build_merge_summary(rows: tuple[MergeWaitBreakdown, ...] | None = None) -> MergeSummary:
    if rows is None:
        rows = build_merge_wait_breakdowns()
    reliable = [row for row in rows if row.measured and row.parks_retained]
    elapsed = sum(row.elapsed_seconds for row in reliable)
    working_share = f"{sum(row.work_seconds for row in reliable) / elapsed:.0%}" if elapsed else ""
    by_cause = {cause: sum(row.wait_seconds[cause] for row in reliable) for cause in WAIT_CAUSES}
    top = max(WAIT_CAUSES, key=lambda cause: by_cause[cause]) if any(by_cause.values()) else ""
    return MergeSummary(
        merged_count=len(rows),
        working_share=working_share,
        top_wait=WAIT_LABELS.get(top, ""),
        interventions_per_merge=(f"{sum(row.hand_cancels for row in rows) / len(rows):.1f}" if rows else ""),
        inferred_hand_tasks_per_merge=(
            f"{sum(row.inferred_hand_tasks for row in rows) / len(rows):.1f}" if rows else ""
        ),
    )

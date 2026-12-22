"""The merge critic's first-run pass rate, one line per completed ISO week, on the owner's pulled digest."""

import datetime as dt
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import ClassVar

from django.utils import timezone

from teatree.core.modelkit.notify_policy import NotifyAudience
from teatree.core.models import BotPing, CriticVerdict
from teatree.core.notify import notify_user
from teatree.core.notify_types import NotifyKind
from teatree.core.review.critic_rubric import llm_items
from teatree.loop.scanners.base import ScanSignal
from teatree.merge_gates.merge_gates import MERGE_TRANSITION

TARGET_PERCENT = 90
SIGNAL = "critic-first-run"
_WEEK = dt.timedelta(days=7)


@dataclass(frozen=True, slots=True)
class Week:
    start: dt.datetime

    @classmethod
    def last_complete(cls, now: dt.datetime) -> "Week":
        utc = now.astimezone(dt.UTC)
        monday = (utc - dt.timedelta(days=utc.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
        return cls(monday - _WEEK)

    @property
    def label(self) -> str:
        year, week, _ = self.start.isocalendar()
        return f"{year}-W{week:02d}"

    @property
    def key(self) -> str:
        return f"{SIGNAL}:{self.label}"

    def holds(self, moment: dt.datetime) -> bool:
        return self.start <= moment < self.start + _WEEK


@dataclass(frozen=True, slots=True)
class FirstRun:
    recorded_at: dt.datetime
    unmet: tuple[str, ...]

    @property
    def passed(self) -> bool:
        return not self.unmet


def first_runs() -> list[FirstRun]:
    required = [item.slug for item in llm_items(MERGE_TRANSITION)]
    seen: set[int] = set()
    runs: list[FirstRun] = []
    for verdict in CriticVerdict.objects.filter(transition=MERGE_TRANSITION).order_by("recorded_at", "pk"):
        if verdict.ticket_id in seen:
            continue
        seen.add(verdict.ticket_id)
        met = {item.slug for item in verdict.item_verdicts() if item.status == item.OK and item.verified}
        runs.append(FirstRun(verdict.recorded_at, tuple(slug for slug in required if slug not in met)))
    return runs


def _percent(passed: int, total: int) -> int:
    return round(100 * passed / total)


def digest_text(week: Week, runs: list[FirstRun]) -> str:
    in_week = [run for run in runs if week.holds(run.recorded_at)]
    if not in_week:
        return f"Merge critic, {week.label}: no ticket reached a first merge verdict."
    passed = sum(run.passed for run in in_week)
    failures = Counter(slug for run in in_week for slug in run.unmet)
    by_item = ", ".join(f"{item.slug} {failures[item.slug]}" for item in llm_items(MERGE_TRANSITION))
    total_passed = sum(run.passed for run in runs)
    return "\n".join(
        [
            (
                f"Merge critic, {week.label}: {passed} of {len(in_week)} tickets passed on the first run "
                f"({_percent(passed, len(in_week))}%), target {TARGET_PERCENT}%."
            ),
            f"First-run failures: {by_item}.",
            f"Since the first recorded verdict: {total_passed} of {len(runs)} ({_percent(total_passed, len(runs))}%).",
        ]
    )


@dataclass(slots=True)
class CriticFirstRunDigestScanner:
    overlay_name: str
    clock: Callable[[], dt.datetime] = timezone.now
    colleague_action: ClassVar[str | None] = None
    name: str = field(default="factory_critic_first_run", init=False)

    def scan(self) -> list[ScanSignal]:
        week = Week.last_complete(self.clock())
        if not BotPing.objects.filter(idempotency_key=week.key).exists():
            notify_user(
                digest_text(week, first_runs()),
                kind=NotifyKind.INFO,
                idempotency_key=week.key,
                audience=NotifyAudience.ADMIN_DELIVERY,
            )
        return []

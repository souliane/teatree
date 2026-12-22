"""One tick of the owner-ask loop: settle workers, close what its check passed, start the capped workers.

A restate that read facts and moved nothing starts no next one until a fact changes (``restated_facts``).
"""

import datetime as dt
import logging
from dataclasses import dataclass, field

from teatree.core.answering.appliers import apply_answered
from teatree.ops.models.owner_ask import OwnerAsk
from teatree.ops.models.owner_ask_dispatch import WORKER_STEPS, OwnerAskDispatch
from teatree.owner_asks import cards, deferrals, filing, restated_facts, stall, verify
from teatree.owner_asks.cards import CardKind
from teatree.owner_asks.delivery import reconcile_failure_duties
from teatree.owner_asks.owner_ask_settings import loop_enabled, stale_after_hours, tick_cap

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class TickReport:
    enabled: bool
    retired: list[int] = field(default_factory=list)
    lost: list[int] = field(default_factory=list)
    closed: list[int] = field(default_factory=list)
    requeued: list[int] = field(default_factory=list)
    stalled: list[int] = field(default_factory=list)
    dispatched: list[int] = field(default_factory=list)
    chased: list[int] = field(default_factory=list)
    bound: list[int] = field(default_factory=list)
    decided: list[int] = field(default_factory=list)
    filing: list[int] = field(default_factory=list)
    unreadable: list[str] = field(default_factory=list)

    def ids(self) -> dict[str, list[int]]:
        return {
            "retired": self.retired,
            "lost": self.lost,
            "requeued": self.requeued,
            "stalled": self.stalled,
            "dispatched": self.dispatched,
            "chased": self.chased,
            "closed": self.closed,
            "bound": self.bound,
            "decided": self.decided,
            "filing": self.filing,
        }

    @property
    def line(self) -> str:
        return " ".join(f"{name}={ids}" for name, ids in self.ids().items())

    @property
    def acted(self) -> bool:
        return any(self.ids().values()) or bool(self.unreadable)


def _stalled_anchors(now: dt.datetime) -> dict[int, int]:
    return {found.ask.pk: found.anchor for found in stall.stalled(now)}


def _start_workers(now: dt.datetime, cap: int) -> tuple[list[int], list[str]]:
    started: list[int] = []
    failed: list[str] = []
    for ask in OwnerAsk.objects.workable(now):
        if len(started) >= cap:
            break
        try:
            hold = restated_facts.hold(ask)
            failed.extend(hold.unreadable)
            row = None if hold.held else OwnerAskDispatch.objects.enqueue(ask)
        except Exception as exc:
            logger.exception("ask:%s: no worker could be started", ask.pk)
            failed.append(f"ask:{ask.pk} no worker could be started: {exc}")
            continue
        if row is not None:
            started.append(row.ask_id)
    return started, failed


def _reopen(now: dt.datetime) -> tuple[list[int], list[int]]:
    hours = stale_after_hours()
    requeued = [
        ask.pk
        for ask in OwnerAsk.objects.stale_and_unflagged(now=now, hours=hours)
        if ask.requeue_as_stale(now=now, hours=hours) is not None
    ]
    stalled = [
        found.ask.pk
        for found in stall.stalled(now)
        if found.ask.state in WORKER_STEPS and found.ask.requeue_as_stalled(since=found.last_activity_at) is not None
    ]
    return requeued, stalled


def _start(now: dt.datetime) -> tuple[list[int], filing.FilingReport, list[str]]:
    cap = tick_cap()
    dispatched, not_started = _start_workers(now, cap)
    return dispatched, filing.file_messages(cap - len(dispatched), now), not_started


def _file_only(now: dt.datetime) -> TickReport:
    filed = filing.file_messages(tick_cap(), now)
    return TickReport(
        enabled=False, bound=filed.bound, decided=filed.decided, filing=filed.started, unreadable=filed.failed
    )


def _chase(now: dt.datetime) -> tuple[list[int], list[int]]:
    still_stalled = {found.ask.pk: found for found in stall.stalled(now)}
    retired = cards.retire_obsolete({pk: found.anchor for pk, found in still_stalled.items()})
    chased = [
        row.pk
        for ask in OwnerAsk.objects.open().prefetch_related("versions")
        for chase in cards.wanted(ask, still_stalled.get(ask.pk))
        if (row := cards.record_once(chase, _stalled_anchors(now) if chase.kind is CardKind.STALLED else None))
        is not None
    ]
    return retired, chased


def tick(now: dt.datetime) -> TickReport:
    """Apply answered cards and run filing on every pass; start ask workers only when the ask loop is on."""
    apply_answered()
    if not loop_enabled():
        return _file_only(now)
    reconciled = reconcile_failure_duties()
    received = restated_facts.receive()
    lost = [row.ask_id for row in OwnerAskDispatch.objects.settle_finished()]
    closed, unreadable = verify.close_delivered_obligations()
    checked, unread_checks = deferrals.close_passed(now)
    requeued, stalled = _reopen(now)
    dispatched, filed, not_started = _start(now)
    retired, chased = _chase(now)
    return TickReport(
        enabled=True,
        retired=retired,
        lost=lost,
        closed=[*reconciled, *closed, *checked],
        requeued=requeued,
        stalled=stalled,
        dispatched=dispatched,
        chased=chased,
        bound=filed.bound,
        decided=filed.decided,
        filing=filed.started,
        unreadable=[*received, *unreadable, *unread_checks, *not_started, *filed.failed],
    )

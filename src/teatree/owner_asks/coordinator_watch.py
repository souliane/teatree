"""The coordinator's own schedule: with no message from anyone, it reads the factory and files what needs attention.

Actionable findings become duty obligations in the work ledger. Recent task failures contribute to the pass tally.
"""

import datetime as dt
import logging
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from io import StringIO
from typing import ClassVar

from django.core.management import call_command
from django.db.models import Q
from django.utils import timezone

from teatree.box_probe.loop_drift import OrderedOff, drifted_loops, ordered_off_past_due, past_due
from teatree.core.admission_governor import pressure_for, read_quota_signal
from teatree.core.admission_pressure import AdmissionPressure, PressureBand
from teatree.core.factory.task_relevance import TOOK_OVER, newer_twin_q
from teatree.core.forge_url import synthetic_loop_umbrella_q
from teatree.core.modelkit.task_failure_taxonomy import NON_REPAIR_KINDS
from teatree.core.models import ReviewRequestPost, Task
from teatree.core.models.approval_policy import COORDINATOR_WATCH_RECORD
from teatree.core.models.deferred_question import DeferredQuestionError
from teatree.loop.scanners.base import ScanSignal
from teatree.loops.enable_verdict import EnablePlanes
from teatree.ops.models.owner_ask import OwnerAsk, OwnerAskError
from teatree.ops.models.owner_ask_confirmation import owner_said_yes_to
from teatree.ops.models.owner_ask_values import Evidence, Obligation
from teatree.ops.models.owner_ask_vocabulary import (
    COORDINATOR_WATCH_REQUESTER,
    HELD_OFF_PREFIX,
    OPEN_STATES,
    Actor,
    AskOrigin,
    AskState,
    RefKind,
    order_named,
    ordered_off_key,
    watch_duty_key,
)
from teatree.owner_asks.cards import ask_whether_order_stands
from teatree.owner_asks.delivery import close_on_read_back
from teatree.owner_asks.obligations import ObligationRefusedError, followed_key, raise_obligation, raise_open_obligation
from teatree.owner_asks.owner_ask_settings import coordinator_watch_enabled

logger = logging.getLogger(__name__)

WATCH_AGENT = "coordinator-watch"
DUTY_WORDS = (
    "The coordinator watch records each pass on this duty. While it is stale no pass has run: find out why the "
    "followup loop did not run the watch, restore it, and record the cause."
)
NOT_READ = "not read"
SHED_OR_WORSE = frozenset({PressureBand.SHED, PressureBand.HALT})
FAILED_WITHIN = dt.timedelta(hours=24)
REVIEW_STALLED_AFTER = dt.timedelta(days=2)
STALLED_REVIEW_KEY = "watch:stalled-review:"


@dataclass(frozen=True, slots=True)
class Finding:
    key: str
    words: str
    order: OrderedOff | None = None
    recurs: bool = False


@dataclass(frozen=True, slots=True)
class Reading:
    seen: str
    findings: tuple[Finding, ...] = ()


def _counted(findings: Iterable[Finding]) -> Reading:
    found = tuple(findings)
    return Reading(str(len(found)), found)


def box_pressure() -> AdmissionPressure:
    return pressure_for(quota=read_quota_signal())


@dataclass(slots=True)
class CoordinatorWatchScanner:
    overlay_name: str
    pressure: Callable[[], AdmissionPressure] = box_pressure
    clock: Callable[[], dt.datetime] = timezone.now
    colleague_action: ClassVar[str | None] = None
    name: str = field(default="factory_coordinator_watch", init=False)

    def scan(self) -> list[ScanSignal]:
        if not coordinator_watch_enabled():
            return []
        now = self.clock()
        readings = {
            "failed tasks": Reading(str(_recent_failure_count(self.overlay_name, now))),
            "stalled reviews": _counted(_stalled_reviews(self.overlay_name, now)),
            "pressure": self._box_pressure(now),
            "held-off loops": _held_off_loops(now),
        }
        raised = _file_all(finding for reading in readings.values() for finding in reading.findings)
        _settle_gone(self.overlay_name)
        _record_pass(self.overlay_name, "; ".join(f"{source}={reading.seen}" for source, reading in readings.items()))
        if not raised:
            return []
        summary = f"coordinator watch: {len(raised)} finding(s) in the work ledger"
        return [
            ScanSignal(
                kind="factory_followup.coordinator_watch", summary=summary, payload={"asks": [a.pk for a in raised]}
            )
        ]

    def _box_pressure(self, now: dt.datetime) -> Reading:
        """Each quota cause at the admission scalar's shed line."""
        try:
            pressure = self.pressure()
        except Exception:
            logger.exception("box pressure unreadable; the quota findings are skipped this pass")
            return Reading(NOT_READ)
        causes = [
            cause
            for cause in pressure.components
            if PressureBand.for_value(cause.value, shed_at=pressure.shed_at) in SHED_OR_WORSE
        ]
        findings = tuple(
            Finding(
                f"watch:{cause.name}:{now:%Y-%m-%d}",
                f"Admission pressure from {cause.name} is at the shed line: {cause.detail}. "
                "Find what is using it and free it.",
            )
            for cause in causes
        )
        return Reading(", ".join(cause.name for cause in causes) or "none", findings)


def _held_off_loops(now: dt.datetime) -> Reading:
    planes = EnablePlanes.resolve(now)
    drift = drifted_loops(planes)
    drifted = past_due(drift.names, now)
    orders = {order.name: order for order in ordered_off_past_due(planes, now)}
    ordered = tuple(orders)
    findings = (
        *(
            Finding(
                f"{HELD_OFF_PREFIX}{name}:{now:%Y-%m-%d}",
                f"The scheduled loop {name} is past its due time and held off by the stored '{drift.posture}' preset "
                "though the shipped one switches it on; apply the shipped preset, or record why it stays off.",
            )
            for name in drifted
        ),
        *(
            Finding(
                ordered_off_key(name, orders[name].set_at),
                f"The scheduled loop {name} is past its due time because of an {order_named(orders[name].set_at)}: "
                f'"{orders[name].reason}". The owner is asked on a card whether the order still stands: their answer '
                "lifts it or keeps it, and either closes this finding.",
                order=orders[name],
            )
            for name in ordered
        ),
    )
    return Reading(", ".join((*drifted, *ordered)) or "none", findings)


def _file(finding: Finding) -> OwnerAsk | None:
    obligation = Obligation(
        origin=AskOrigin.DUTY, requester=COORDINATOR_WATCH_REQUESTER, key=finding.key, what=finding.words
    )
    try:
        if finding.recurs:
            return raise_open_obligation(obligation, follows=(AskState.ACKNOWLEDGED,))
        return raise_obligation(obligation)
    except ObligationRefusedError as exc:
        logger.warning("watch finding %s is left unfiled: %s", finding.key, exc)
        return None


def _file_all(findings: Iterable[Finding]) -> list[OwnerAsk]:
    """The ledger row of each finding the ledger took, with the owner asked once about each standing order."""
    raised = []
    for finding in findings:
        if (ask := _file(finding)) is None:
            continue
        raised.append(ask)
        if finding.order is not None and ask.state in OPEN_STATES:
            _put_order_to_the_owner(ask, finding.order)
    return raised


def _put_order_to_the_owner(ask: OwnerAsk, order: OrderedOff) -> None:
    try:
        ask_whether_order_stands(ask, loop=order.name, set_at=order.set_at, reason=order.reason)
    except (OwnerAskError, DeferredQuestionError) as exc:
        logger.warning("the order on loop %s could not be put to the owner: %s", order.name, exc)


def _standing_duty(overlay: str) -> OwnerAsk | None:
    """The overlay's open record of the watch: a closed one is followed by a fresh one, a withdrawn one ends it."""
    duty = raise_open_obligation(
        Obligation(
            origin=AskOrigin.DUTY, requester=COORDINATOR_WATCH_REQUESTER, key=watch_duty_key(overlay), what=DUTY_WORDS
        ),
        follows=(AskState.ACKNOWLEDGED,),
    )
    return duty if duty.state in OPEN_STATES else None


def _record_pass(overlay: str, observed: str) -> None:
    if not owner_said_yes_to(COORDINATOR_WATCH_RECORD) or (duty := _standing_duty(overlay)) is None:
        return
    if not duty.agent_id:
        call_command("asks", "link", str(duty.pk), "--agent-id", WATCH_AGENT, stdout=StringIO())
    duty.record_evidence(Evidence(RefKind.NOTE, "watch-pass", observed), actor=Actor.LOOP)


def _recent_failure_count(overlay: str, now: dt.datetime) -> int:
    return (
        Task.objects.filter(status=Task.Status.FAILED, ticket__overlay=overlay)
        .filter(Q(created_at__gte=now - FAILED_WITHIN) | Q(attempts__ended_at__gte=now - FAILED_WITHIN))
        .exclude(failure_kind__in=NON_REPAIR_KINDS)
        .exclude(synthetic_loop_umbrella_q("ticket__issue_url"))
        .exclude(newer_twin_q(TOOK_OVER))
        .distinct()
        .count()
    )


def _gone(ask: OwnerAsk, overlay: str) -> str:
    """What shows the finding behind *ask* is gone, read now; empty while it stands or this overlay cannot tell."""
    key = followed_key(ask.origin_key)
    if not key.startswith(STALLED_REVIEW_KEY):
        return ""
    posts = ReviewRequestPost.objects.filter(overlay=overlay, mr_url=key.removeprefix(STALLED_REVIEW_KEY))
    if not posts.exists() or posts.filter(done_at__isnull=True).exists():
        return ""
    return "the review request was answered"


def _settle_gone(overlay: str) -> list[int]:
    """Settle each open finding of the watch whose cause is gone, so no worker is sent to restate it again."""
    settled: list[int] = []
    findings = OwnerAsk.objects.filter(
        origin=AskOrigin.DUTY,
        requester=COORDINATOR_WATCH_REQUESTER,
        state__in=OPEN_STATES,
        origin_key__startswith=STALLED_REVIEW_KEY,
    )
    for ask in findings.order_by("pk"):
        if not (observed := _gone(ask, overlay)):
            continue
        try:
            close_on_read_back(ask, Evidence(RefKind.CONDITION, ask.origin_key, observed))
        except OwnerAskError as exc:
            logger.warning("the finding %s is gone but stays open: %s", ask.origin_key, exc)
            continue
        settled.append(ask.pk)
    return settled


def _stalled_reviews(overlay: str, now: dt.datetime) -> Iterator[Finding]:
    """This overlay's review requests nobody answered in time; a row no overlay owns is not read."""
    waiting = ReviewRequestPost.objects.filter(
        overlay=overlay, done_at__isnull=True, created_at__lte=now - REVIEW_STALLED_AFTER
    )
    for post in waiting.order_by("pk"):
        yield Finding(
            f"{STALLED_REVIEW_KEY}{post.mr_url}",
            f"The review request for {post.mr_url} has had no answer since {post.created_at:%Y-%m-%d}; chase it.",
            recurs=True,
        )

"""Health signals for the coordinator conversation: unanswered messages, slow replies and reactions, cost, cache use."""

import datetime as dt
from collections.abc import Iterator

from django.db.models import OuterRef, Subquery
from django.utils import timezone

from teatree.core.factory.health_signal import HealthSignal, SignalCollection
from teatree.core.modelkit.phases import COORDINATING_PHASE, phase_spellings
from teatree.core.models import LIMIT_PARKED_PREFIX, OutboundClaim, PendingChatInjection, Task, TaskAttempt
from teatree.core.models.known_issue import KnownIssue
from teatree.core.notify_ledger import COORDINATOR_REPLY_KEY_PREFIX
from teatree.core.retention.owner_registry import configured_slack_owner_ids

_UNANSWERED_AFTER = dt.timedelta(seconds=120)
_LOOKBACK = dt.timedelta(hours=24)

_HOUR = dt.timedelta(hours=1)
_SLOW_REACTION_AFTER = dt.timedelta(seconds=5)
_BREACHES_BEFORE_RED = 3
_COST_LIMIT_USD = 5.0
_CACHE_READ_SHARE_FLOOR = 0.8
_UNMEASURED = "the limit is a target from the spec, not measured"


def _unanswered_owner_messages() -> int:
    now = timezone.now()
    return (
        PendingChatInjection.objects.filter(
            received_at__range=(now - _LOOKBACK, now - _UNANSWERED_AFTER),
            answered_at__isnull=True,
            loop_response_confirmed_at__isnull=True,
        )
        .sent_by_owners(configured_slack_owner_ids())
        .count()
    )


def _coordinators_parked_on_a_window() -> int:
    last_error = TaskAttempt.objects.effective().filter(task=OuterRef("pk")).order_by("-pk").values("error")[:1]
    return (
        Task.objects.filter(
            phase__in=phase_spellings(COORDINATING_PHASE), status=Task.Status.PENDING, not_before__gt=timezone.now()
        )
        .annotate(last_error=Subquery(last_error))
        .filter(last_error__startswith=LIMIT_PARKED_PREFIX)
        .count()
    )


def _first_reply_waits(messages: list[PendingChatInjection], since: dt.datetime) -> Iterator[dt.timedelta]:
    replies: dict[str, list[dt.datetime]] = {}
    for extra, claimed_at in (
        OutboundClaim.objects.filter(idempotency_key__startswith=COORDINATOR_REPLY_KEY_PREFIX, claim_ts__gte=since)
        .order_by("claim_ts")
        .values_list("extra", "claim_ts")
    ):
        replies.setdefault(extra.get("channel", ""), []).append(claimed_at)
    for message in messages:
        if message.answered_at is None:
            continue
        # The claim key carries the reply's ts, not the message's: the row's answer stamp bounds which claim is its own.
        in_time = (at for at in replies.get(message.channel, ()) if message.received_at <= at <= message.answered_at)
        if (replied_at := next(in_time, None)) is not None:
            yield replied_at - message.received_at


def _last_hour_signals() -> Iterator[HealthSignal]:
    since = timezone.now() - _HOUR
    messages = list(
        PendingChatInjection.objects.filter(received_at__gte=since).sent_by_owners(configured_slack_owner_ids())
    )
    slow_replies = sum(wait > _UNANSWERED_AFTER for wait in _first_reply_waits(messages, since))
    slow_reactions = sum(
        message.eyes_reacted_at - message.received_at > _SLOW_REACTION_AFTER
        for message in messages
        if message.eyes_reacted_at is not None
    )
    spend = TaskAttempt.objects.filter(
        task__phase__in=phase_spellings(COORDINATING_PHASE), ended_at__gte=since
    ).cost_breakdown()
    cache_read_share = min(spend.per_phase_cache_hit_ratio.values(), default=1.0)

    critical, warning = KnownIssue.Severity.CRITICAL, KnownIssue.Severity.WARNING
    rows = (
        (
            slow_replies >= _BREACHES_BEFORE_RED,
            "coordinator:first-reply-slow",
            critical,
            "coordinator_latency",
            f"admin messages first answered after more than 120 s in the last hour: {slow_replies}",
        ),
        (
            slow_reactions >= _BREACHES_BEFORE_RED,
            "coordinator:first-reaction-slow",
            critical,
            "coordinator_latency",
            f"admin messages first reacted to after more than 5 s in the last hour: {slow_reactions}",
        ),
        (
            spend.total_usd > _COST_LIMIT_USD,
            "coordinator:cost-per-active-hour",
            warning,
            "coordinator_cost",
            f"coordinator cost in the last hour above {_COST_LIMIT_USD:.0f} USD: {spend.total_usd:.2f} USD",
        ),
        (
            cache_read_share < _CACHE_READ_SHARE_FLOOR,
            "coordinator:cache-read-share-low",
            warning,
            "coordinator_cost",
            f"coordinator cache-read share of input tokens in the last hour below 80%: {cache_read_share:.0%}",
        ),
    )
    for breached, fingerprint, severity, kind, summary in rows:
        if breached:
            yield HealthSignal(
                fingerprint=fingerprint, severity=severity, kind=kind, summary=f"{summary} ({_UNMEASURED})"
            )


def coordinator_signals() -> SignalCollection:
    counts = (
        (
            "coordinator:owner-message-unanswered",
            "owner messages with no confirmed reply after 120 s",
            _unanswered_owner_messages(),
        ),
        (
            "coordinator:parked-on-usage-window",
            "coordinating tasks parked on a usage window",
            _coordinators_parked_on_a_window(),
        ),
    )
    return SignalCollection(
        (
            *(
                HealthSignal(
                    fingerprint=fingerprint,
                    severity=KnownIssue.Severity.WARNING,
                    kind="coordinator_latency",
                    summary=f"{label}: {count}",
                )
                for fingerprint, label, count in counts
                if count > 0
            ),
            *_last_hour_signals(),
        )
    )

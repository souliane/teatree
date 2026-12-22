"""The owner's conversation as health signals: a message nobody answered, a coordinator waiting on a window."""

import datetime as dt
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from teatree.core.factory.operational_health import collect_signals
from teatree.core.models import (
    LIMIT_PARKED_PREFIX,
    OutboundClaim,
    PendingChatInjection,
    Session,
    Task,
    TaskAttempt,
    Ticket,
)
from teatree.core.notify_ledger import coordinator_reply_key, record_outbound_claim

_OWNER = "U_OWNER"
_OWNER_IDS = "teatree.core.factory.coordinator_health.configured_slack_owner_ids"
_UNANSWERED = "coordinator:owner-message-unanswered"
_WINDOW_PARKED = "coordinator:parked-on-usage-window"
_SLOW_REPLIES = "coordinator:first-reply-slow"
_SLOW_REACTIONS = "coordinator:first-reaction-slow"
_COST = "coordinator:cost-per-active-hour"
_CACHE_SHARE = "coordinator:cache-read-share-low"
_NEW_SIGNALS = (_SLOW_REPLIES, _SLOW_REACTIONS, _COST, _CACHE_SHARE)


def _signals() -> dict[str, str]:
    with patch(_OWNER_IDS, return_value={"": _OWNER}):
        return {signal.fingerprint: signal.summary for signal in collect_signals().signals}


def _owner_message(*, seconds_ago: int, user_id: str = _OWNER) -> PendingChatInjection:
    received = timezone.now() - dt.timedelta(seconds=seconds_ago)
    return PendingChatInjection.objects.create(
        channel="D-OWNER", slack_ts=f"{received.timestamp():.6f}", user_id=user_id, text="hello", received_at=received
    )


class TestAnOwnerMessageNobodyConfirmedAnswering(TestCase):
    def test_it_appears_after_two_minutes_and_clears_once_the_reply_is_confirmed(self) -> None:
        message = _owner_message(seconds_ago=121)

        assert _UNANSWERED in _signals()

        PendingChatInjection.objects.filter(pk=message.pk).update(loop_response_confirmed_at=timezone.now())

        assert _UNANSWERED not in _signals()

    def test_a_message_younger_than_two_minutes_is_not_yet_a_signal(self) -> None:
        with patch("django.utils.timezone.now", return_value=timezone.now()):
            _owner_message(seconds_ago=119)

            assert _UNANSWERED not in _signals()

    def test_an_agent_reply_clears_it_as_well(self) -> None:
        message = _owner_message(seconds_ago=300)
        PendingChatInjection.objects.filter(pk=message.pk).update(answered_at=timezone.now())

        assert _UNANSWERED not in _signals()

    def test_a_message_from_somebody_who_is_not_the_owner_is_not_counted(self) -> None:
        _owner_message(seconds_ago=300, user_id="U_SOMEONE_ELSE")

        assert _UNANSWERED not in _signals()

    def test_the_summary_counts_the_waiting_messages(self) -> None:
        _owner_message(seconds_ago=300)
        _owner_message(seconds_ago=400)

        assert _signals()[_UNANSWERED].endswith(": 2")


def _coordinating_task(*, parked_for: dt.timedelta | None, parked_reason: str = "") -> Task:
    ticket = Ticket.objects.create(issue_url="https://example.com/i/1", role=Ticket.Role.AUTHOR)
    task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="coordinating")
    if parked_for is not None:
        TaskAttempt.objects.create(task=task, ended_at=timezone.now(), exit_code=1, error=parked_reason)
        task.park(not_before=timezone.now() + parked_for)
    return task


class TestACoordinatingTaskParkedOnAUsageWindow(TestCase):
    def test_it_appears_while_parked_and_clears_once_the_park_has_elapsed(self) -> None:
        task = _coordinating_task(
            parked_for=dt.timedelta(hours=2), parked_reason=f"{LIMIT_PARKED_PREFIX}admission: window active"
        )

        assert _WINDOW_PARKED in _signals()

        Task.objects.filter(pk=task.pk).update(not_before=timezone.now() - dt.timedelta(seconds=1))

        assert _WINDOW_PARKED not in _signals()

    def test_a_park_that_is_not_a_usage_window_is_not_counted(self) -> None:
        _coordinating_task(parked_for=dt.timedelta(hours=2), parked_reason="checkout_parked: busy")

        assert _WINDOW_PARKED not in _signals()

    def test_another_phase_parked_on_a_window_is_not_counted(self) -> None:
        task = _coordinating_task(
            parked_for=dt.timedelta(hours=2), parked_reason=f"{LIMIT_PARKED_PREFIX}admission: window active"
        )
        Task.objects.filter(pk=task.pk).update(phase="coding")

        assert _WINDOW_PARKED not in _signals()


def _age_out_of_the_hour() -> None:
    PendingChatInjection.objects.update(received_at=timezone.now() - dt.timedelta(minutes=61))


def _replied_message(*, seconds_ago: int, replied_after: int, by_the_coordinator: bool = True) -> None:
    message = _owner_message(seconds_ago=seconds_ago)
    replied_at = message.received_at + dt.timedelta(seconds=replied_after)
    if by_the_coordinator:
        key = coordinator_reply_key(message.channel, f"{replied_at.timestamp():.6f}")
        record_outbound_claim(idempotency_key=key, target_url="", channel=message.channel, posted_ts=message.slack_ts)
        OutboundClaim.objects.filter(idempotency_key=key).update(claim_ts=replied_at)
    PendingChatInjection.objects.filter(pk=message.pk).update(answered_at=replied_at)


class TestFirstRepliesSlowerThanTwoMinutes(TestCase):
    def test_three_in_an_hour_appear_and_clear_once_they_are_older_than_the_hour(self) -> None:
        for seconds_ago in (1800, 1500, 1200):
            _replied_message(seconds_ago=seconds_ago, replied_after=121)

        assert _SLOW_REPLIES in _signals()

        _age_out_of_the_hour()

        assert _SLOW_REPLIES not in _signals()

    def test_two_slow_replies_are_not_yet_a_signal(self) -> None:
        for seconds_ago in (1800, 1500):
            _replied_message(seconds_ago=seconds_ago, replied_after=121)

        assert _SLOW_REPLIES not in _signals()

    def test_replies_inside_two_minutes_are_not_counted(self) -> None:
        for seconds_ago in (1800, 1500, 1200):
            _replied_message(seconds_ago=seconds_ago, replied_after=119)

        assert _SLOW_REPLIES not in _signals()

    def test_an_answer_with_no_coordinator_reply_claim_is_not_counted(self) -> None:
        for seconds_ago in (1800, 1500, 1200):
            _replied_message(seconds_ago=seconds_ago, replied_after=121, by_the_coordinator=False)

        assert _SLOW_REPLIES not in _signals()


def _reacted_message(*, seconds_ago: int, reacted_after: int) -> None:
    message = _owner_message(seconds_ago=seconds_ago)
    PendingChatInjection.objects.filter(pk=message.pk).update(
        eyes_reacted_at=message.received_at + dt.timedelta(seconds=reacted_after)
    )


class TestFirstReactionsSlowerThanFiveSeconds(TestCase):
    def test_three_in_an_hour_appear_and_clear_once_they_are_older_than_the_hour(self) -> None:
        for seconds_ago in (1800, 1500, 1200):
            _reacted_message(seconds_ago=seconds_ago, reacted_after=6)

        assert _SLOW_REACTIONS in _signals()

        _age_out_of_the_hour()

        assert _SLOW_REACTIONS not in _signals()

    def test_two_slow_reactions_and_any_number_of_fast_ones_are_not_a_signal(self) -> None:
        for seconds_ago, reacted_after in ((1800, 6), (1500, 6), (1200, 4), (900, 4)):
            _reacted_message(seconds_ago=seconds_ago, reacted_after=reacted_after)

        assert _SLOW_REACTIONS not in _signals()


def _coordinating_attempt(*, phase: str = "coordinating", **usage: float) -> TaskAttempt:
    task = _coordinating_task(parked_for=None)
    Task.objects.filter(pk=task.pk).update(phase=phase)
    return TaskAttempt.objects.create(task=task, ended_at=timezone.now(), exit_code=0, **usage)


class TestTheCoordinatorCostOfTheLastHour(TestCase):
    def test_more_than_five_dollars_appears_and_clears_once_the_attempt_is_older_than_the_hour(self) -> None:
        attempt = _coordinating_attempt(cost_usd=5.01)

        assert _COST in _signals()

        completion = timezone.now() - dt.timedelta(minutes=61)
        TaskAttempt.objects.filter(pk=attempt.pk).update(started_at=completion, ended_at=completion)

        assert _COST not in _signals()

    def test_the_attempts_of_the_hour_are_summed(self) -> None:
        first = _coordinating_attempt(cost_usd=3.0)
        TaskAttempt.objects.create(task=first.task, ended_at=timezone.now(), exit_code=0, cost_usd=2.5)

        assert _COST in _signals()

    def test_five_dollars_or_less_is_not_a_signal(self) -> None:
        _coordinating_attempt(cost_usd=5.0)

        assert _COST not in _signals()

    def test_another_phase_is_not_counted(self) -> None:
        _coordinating_attempt(phase="coding", cost_usd=50.0)

        assert _COST not in _signals()


class TestTheCoordinatorCacheReadShareOfTheLastHour(TestCase):
    def test_a_share_below_eighty_percent_appears_and_clears_once_the_share_recovers(self) -> None:
        attempt = _coordinating_attempt(cost_usd=0.1, input_tokens=300, cache_read_tokens=700)

        assert _CACHE_SHARE in _signals()

        TaskAttempt.objects.filter(pk=attempt.pk).update(cache_read_tokens=1200)

        assert _CACHE_SHARE not in _signals()

    def test_cache_writes_count_as_input_that_was_not_read_from_the_cache(self) -> None:
        _coordinating_attempt(cost_usd=0.1, input_tokens=100, cache_write_tokens=200, cache_read_tokens=1000)

        assert _CACHE_SHARE in _signals()

    def test_an_hour_with_no_recorded_tokens_is_not_a_signal(self) -> None:
        _coordinating_attempt(cost_usd=0.1)

        assert _CACHE_SHARE not in _signals()


class TestEveryNewSignalSaysItsLimitIsNotMeasured(TestCase):
    def test_each_summary_names_the_limit_as_an_unmeasured_target(self) -> None:
        for seconds_ago in (1800, 1500, 1200):
            _replied_message(seconds_ago=seconds_ago, replied_after=121)
        for seconds_ago in (1700, 1400, 1100):
            _reacted_message(seconds_ago=seconds_ago, reacted_after=6)
        _coordinating_attempt(cost_usd=5.01, input_tokens=300, cache_read_tokens=700)

        signals = _signals()

        assert [name for name in _NEW_SIGNALS if "not measured" not in signals[name]] == []

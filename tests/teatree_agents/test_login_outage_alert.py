"""Each outage of every subscription login is announced under its own key, so the ledger never silences a later one."""

import datetime as dt
import logging
import os
from unittest.mock import patch

from django.test import TestCase

import teatree.agents.login_outage_alert as outage_alerts
from teatree.agents.login_outage_alert import announce_every_login_out
from teatree.core.models import AnthropicTokenUsage, ConfigSetting, TaskAttempt, UsageWindowState
from teatree.core.models.anthropic_token_usage import TokenHealthReading
from teatree.credential_health import SourceHealth, set_aside
from teatree.paid_gate import ALL_ACCOUNTS_EXHAUSTED_CAUSE, UNREAD_GRACE, paid_verdict

NOW = dt.datetime(2026, 11, 26, 20, 0, tzinfo=dt.UTC)
ACCOUNT, OTHER = "anthropic/j/oauth", "anthropic/p/oauth"
MINUTE = dt.timedelta(minutes=1)
WEEKLY_RESET = NOW + dt.timedelta(days=3)


def _announced_keys(at: dt.datetime) -> list[str]:
    keys: list[str] = []
    announce_every_login_out(
        paid_verdict(at), lambda _text, **kwargs: keys.append(kwargs["idempotency_key"]), logging.getLogger(__name__)
    )
    return keys


def _read(account: str, *, spent: bool, at: dt.datetime, reset_7d: dt.datetime | None = None) -> None:
    reading = TokenHealthReading(
        organization_id=f"org-{account}",
        utilization_5h=0.1,
        utilization_7d=1.0 if spent else 0.2,
        status_5h="allowed",
        status_7d="allowed",
        reset_5h=None,
        reset_7d=reset_7d,
    )
    AnthropicTokenUsage.objects.record(account, reading, now=at)


class TestTheAmbientLogin(TestCase):
    @staticmethod
    def _open_plan_window(*, resets_at: dt.datetime, now: dt.datetime) -> UsageWindowState:
        return UsageWindowState.record_limit(
            lane=TaskAttempt.Lane.SUBSCRIPTION, cause=ALL_ACCOUNTS_EXHAUSTED_CAUSE, resets_at=resets_at, now=now
        )

    def test_each_plan_window_is_announced_once_under_its_own_key(self) -> None:
        first_reset = NOW + dt.timedelta(hours=5)
        first_window = self._open_plan_window(resets_at=first_reset, now=NOW)
        first_outage = _announced_keys(NOW)
        self._open_plan_window(resets_at=first_reset + MINUTE, now=NOW + 10 * MINUTE)
        first_outage += _announced_keys(NOW + 30 * MINUTE)
        first_window.clear(first_reset)
        second_start = first_reset + dt.timedelta(hours=1)
        self._open_plan_window(resets_at=second_start + dt.timedelta(days=2), now=second_start)

        second_outage = _announced_keys(second_start)

        assert len(set(first_outage)) == 1
        assert len(second_outage) == 1
        assert second_outage[0] not in first_outage


class TestStoredLogins(TestCase):
    def setUp(self) -> None:
        ConfigSetting.objects.set_value("anthropic_oauth_pass_paths", [ACCOUNT, OTHER])

    def test_each_run_of_spent_readings_is_announced_once_under_its_own_key(self) -> None:
        _read(OTHER, spent=True, at=NOW)
        _read(ACCOUNT, spent=True, at=NOW)
        first_outage = _announced_keys(NOW)
        _read(OTHER, spent=True, at=NOW + 6 * MINUTE)
        _read(ACCOUNT, spent=True, at=NOW + 6 * MINUTE)
        first_outage_read_again = _announced_keys(NOW + 6 * MINUTE)
        _read(ACCOUNT, spent=False, at=NOW + 12 * MINUTE)
        _read(OTHER, spent=True, at=NOW + 12 * MINUTE)
        between_outages = _announced_keys(NOW + 12 * MINUTE)
        _read(ACCOUNT, spent=True, at=NOW + 20 * MINUTE)
        _read(OTHER, spent=True, at=NOW + 20 * MINUTE)
        second_outage = _announced_keys(NOW + 20 * MINUTE)

        assert len(first_outage) == 1
        assert first_outage_read_again == first_outage
        assert between_outages == []
        assert len(second_outage) == 1
        assert second_outage != first_outage

    def test_a_login_spent_until_a_known_reset_while_another_is_held_again_starts_a_new_outage(self) -> None:
        _read(ACCOUNT, spent=True, at=NOW, reset_7d=WEEKLY_RESET)
        set_aside(OTHER, SourceHealth.INVALID, now=NOW + MINUTE, value="a-revoked-token")
        first_outage = _announced_keys(NOW + 2 * MINUTE)
        _read(OTHER, spent=False, at=NOW + 10 * MINUTE)
        between_outages = _announced_keys(NOW + 10 * MINUTE)
        set_aside(OTHER, SourceHealth.INVALID, now=NOW + 20 * MINUTE, value="a-revoked-token")

        second_outage = _announced_keys(NOW + 20 * MINUTE)

        assert len(first_outage) == 1
        assert between_outages == []
        assert len(second_outage) == 1
        assert second_outage != first_outage

    def test_a_login_that_stays_spent_while_another_recovers_and_goes_unread_again_starts_a_new_outage(self) -> None:
        _read(ACCOUNT, spent=True, at=NOW)
        AnthropicTokenUsage.objects.mark_unread(OTHER, now=NOW + MINUTE)
        _read(ACCOUNT, spent=True, at=NOW + UNREAD_GRACE + 5 * MINUTE)
        first_outage = _announced_keys(NOW + UNREAD_GRACE + 5 * MINUTE)
        _read(ACCOUNT, spent=True, at=NOW + 25 * MINUTE)
        _read(OTHER, spent=False, at=NOW + 25 * MINUTE)
        between_outages = _announced_keys(NOW + 25 * MINUTE)
        AnthropicTokenUsage.objects.mark_unread(OTHER, now=NOW + 30 * MINUTE)
        second_outage_start = NOW + 30 * MINUTE + UNREAD_GRACE + 5 * MINUTE
        _read(ACCOUNT, spent=True, at=second_outage_start)

        second_outage = _announced_keys(second_outage_start)

        assert len(first_outage) == 1
        assert between_outages == []
        assert len(second_outage) == 1
        assert second_outage != first_outage

    def test_a_login_read_as_spent_while_it_was_unreadable_keeps_the_outage_it_was_announced_under(self) -> None:
        _read(ACCOUNT, spent=True, at=NOW, reset_7d=WEEKLY_RESET)
        AnthropicTokenUsage.objects.mark_unread(OTHER, now=NOW + MINUTE)
        announced_at = NOW + MINUTE + UNREAD_GRACE
        announced = _announced_keys(announced_at)
        read_at = announced_at + 5 * MINUTE
        _read(OTHER, spent=True, at=read_at, reset_7d=NOW + dt.timedelta(hours=10))

        after_the_read = _announced_keys(read_at)

        assert len(announced) == 1
        assert after_the_read == announced


class TestStuckPaidOrder(TestCase):
    def setUp(self) -> None:
        self.enterContext(patch("django.utils.timezone.now", return_value=NOW))
        self.enterContext(patch.dict(os.environ, {"ANTHROPIC_API_KEY": "sk-ant-test"}))
        ConfigSetting.objects.set_value("anthropic_oauth_pass_paths", [ACCOUNT, OTHER])
        set_aside(ACCOUNT, SourceHealth.INVALID, now=NOW, value="revoked-first")
        set_aside(OTHER, SourceHealth.INVALID, now=NOW, value="revoked-second")

    @staticmethod
    def _announcements(reset: dt.datetime = WEEKLY_RESET) -> list[tuple[str, str]]:
        notices: list[tuple[str, str]] = []

        def notify(text: str, **kwargs: object) -> None:
            notices.append((text, str(kwargs["idempotency_key"])))

        outage_alerts.announce_paid_order_stuck(reset, notify, logging.getLogger(__name__))
        return notices

    def test_refused_logins_beside_a_usable_key_explain_why_the_factory_still_waits(self) -> None:
        notices = self._announcements()

        assert len(notices) == 1
        assert "API key is healthy" in notices[0][0]
        assert ACCOUNT in notices[0][0]
        assert OTHER in notices[0][0]
        assert "invalid" in notices[0][0]
        assert notices[0][1] == f"paid_order_stuck:{WEEKLY_RESET.isoformat()}"

    def test_repeated_checks_share_the_outage_key_and_a_new_reset_gets_a_new_key(self) -> None:
        first = self._announcements()

        assert self._announcements() == first
        assert self._announcements(WEEKLY_RESET + dt.timedelta(days=1))[0][1] != first[0][1]

    def test_a_measured_spent_login_opens_fallback_instead_of_announcing_a_stuck_order(self) -> None:
        _read(ACCOUNT, spent=True, at=NOW, reset_7d=WEEKLY_RESET)

        assert self._announcements() == []

    def test_a_login_with_room_keeps_the_factory_on_the_subscription(self) -> None:
        _read(ACCOUNT, spent=False, at=NOW)

        assert self._announcements() == []

    def test_an_absent_key_cannot_be_reported_as_a_healthy_fallback(self) -> None:
        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": ""}):
            assert self._announcements() == []

    def test_an_exhausted_key_cannot_be_reported_as_a_healthy_fallback(self) -> None:
        key = "anthropic/test/api-key"
        ConfigSetting.objects.set_value("anthropic_api_key_pass_paths", [key])
        set_aside(key, SourceHealth.CREDIT_EXHAUSTED, now=NOW, value="depleted-key")

        assert self._announcements() == []

    def test_an_empty_subscription_pool_is_not_a_stuck_order(self) -> None:
        ConfigSetting.objects.set_value("anthropic_oauth_pass_paths", [])

        assert self._announcements() == []

    def test_a_failed_notice_does_not_break_outage_recovery(self) -> None:
        def notify(_text: str, **_kwargs: object) -> None:
            msg = "transport unavailable"
            raise RuntimeError(msg)

        with self.assertLogs(__name__, level="WARNING") as captured:
            outage_alerts.announce_paid_order_stuck(WEEKLY_RESET, notify, logging.getLogger(__name__))

        assert "stuck paid order" in captured.output[0]

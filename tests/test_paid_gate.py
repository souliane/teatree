"""The paid verdict (``teatree.paid_gate``): a paid route opens only once no subscription login can serve."""

import datetime as dt
from unittest.mock import Mock

from django.test import TestCase

from teatree.core.models import AnthropicTokenUsage, ConfigSetting, TaskAttempt, UsageWindowState
from teatree.core.models.anthropic_token_usage import TokenHealthReading
from teatree.credential_config import ENV_OAUTH_ACCOUNT
from teatree.credential_health import SourceHealth, set_aside
from teatree.credential_refresh import AccountProber, refresh_oauth_readings
from teatree.paid_gate import ALL_ACCOUNTS_EXHAUSTED_CAUSE, UNREAD_GRACE, LoginState, paid_verdict, reread_logins

NOW = dt.datetime(2026, 11, 26, 20, 0, tzinfo=dt.UTC)
LATER = NOW + UNREAD_GRACE + dt.timedelta(minutes=1)
_OAUTH_SETTING = "anthropic_oauth_pass_paths"
J, P, C = "anthropic/j/oauth", "anthropic/p/oauth", "anthropic/c/oauth"


def _reading(
    *, week: float, organization: str, five_hour: float | None = 0.1, resets_in: dt.timedelta = dt.timedelta(days=3)
) -> TokenHealthReading:
    return TokenHealthReading(
        organization_id=organization,
        utilization_5h=five_hour,
        utilization_7d=week,
        status_5h="allowed",
        status_7d="allowed",
        reset_5h=None,
        reset_7d=NOW + resets_in,
    )


def _record(path: str, *, week: float, organization: str = "") -> None:
    AnthropicTokenUsage.objects.record(path, _reading(week=week, organization=organization or f"org-{path}"), now=NOW)


def _states(*, at: dt.datetime = NOW) -> dict[str, LoginState]:
    return {login.account: login.state for login in paid_verdict(at).logins}


class PaidGateCase(TestCase):
    @staticmethod
    def _pool(*paths: str) -> None:
        ConfigSetting.objects.set_value(_OAUTH_SETTING, list(paths))


class TestEachLoginIsInOneState(PaidGateCase):
    def test_a_fresh_reading_with_room_is_room_and_a_measured_refusal_is_spent(self) -> None:
        self._pool(J, P)
        _record(J, week=0.3)
        _record(P, week=1.0)

        assert _states() == {J: LoginState.ROOM, P: LoginState.SPENT}

    def test_a_measured_refusal_with_no_reset_is_spent_and_names_no_reset(self) -> None:
        self._pool(J)
        AnthropicTokenUsage.objects.record(
            J,
            TokenHealthReading(
                organization_id="org-j",
                utilization_5h=0.1,
                utilization_7d=1.0,
                status_5h="allowed",
                status_7d="allowed",
                reset_5h=None,
                reset_7d=None,
            ),
            now=NOW,
        )

        verdict = paid_verdict(NOW)

        assert [(login.state, login.detail) for login in verdict.logins] == [(LoginState.SPENT, "no reset known")]
        assert verdict.outage == f"since-{NOW.isoformat()}"

    def test_a_refusal_no_reading_confirms_is_unconfirmed_never_spent(self) -> None:
        self._pool(J)
        set_aside(J, SourceHealth.USAGE_WINDOW, now=NOW)

        assert _states() == {J: LoginState.UNCONFIRMED}

    def test_a_login_with_no_fresh_reading_is_unread_until_the_grace_has_passed(self) -> None:
        self._pool(J)
        AnthropicTokenUsage.objects.mark_unread(J, now=NOW)

        assert _states(at=NOW + UNREAD_GRACE - dt.timedelta(seconds=1)) == {J: LoginState.UNREAD}
        assert _states(at=NOW + UNREAD_GRACE) == {J: LoginState.CANNOT_SERVE}

    def test_a_login_whose_reading_has_gone_stale_is_unread_while_another_is_out(self) -> None:
        self._pool(J, P)
        AnthropicTokenUsage.objects.record(J, _reading(week=0.3, organization="org-j"), now=NOW - dt.timedelta(days=6))
        _record(P, week=1.0)

        assert _states() == {J: LoginState.UNREAD, P: LoginState.SPENT}

    def test_a_login_held_for_a_refusal_with_no_reset_cannot_serve(self) -> None:
        self._pool(J)
        set_aside(J, SourceHealth.INVALID, now=NOW, value="a-revoked-token")

        assert _states() == {J: LoginState.CANNOT_SERVE}


class TestEveryLoginOut(PaidGateCase):
    def test_every_login_spent_opens_them(self) -> None:
        self._pool(J, P)
        _record(J, week=1.0)
        _record(P, week=1.0)

        assert paid_verdict(NOW).opens_metered is True

    def test_a_failed_read_of_a_still_fresh_reading_starts_the_clock_only_once_it_goes_stale(self) -> None:
        self._pool(J, P)
        _record(J, week=1.0)
        AnthropicTokenUsage.objects.record(
            P, _reading(week=1.0, organization="org-p", resets_in=dt.timedelta(hours=2)), now=NOW
        )
        failing = Mock(spec=AccountProber)
        failing.read.return_value = None
        refresh_oauth_readings([J, P], now=NOW + dt.timedelta(hours=1), prober=failing, only_stale=False)
        frees_up = NOW + dt.timedelta(hours=2)
        just_stale = frees_up + dt.timedelta(seconds=1)

        assert _states(at=just_stale) == {J: LoginState.SPENT, P: LoginState.UNREAD}
        assert paid_verdict(just_stale).opens_metered is False
        assert _states(at=frees_up + UNREAD_GRACE) == {J: LoginState.SPENT, P: LoginState.CANNOT_SERVE}

    def test_logins_that_cannot_serve_with_none_measured_spent_open_nothing(self) -> None:
        self._pool(J, P)
        set_aside(J, SourceHealth.INVALID, now=NOW, value="a-revoked-token")
        AnthropicTokenUsage.objects.mark_unread(P, now=NOW)

        assert paid_verdict(LATER).opens_metered is False

    def test_a_synthesized_refusal_never_counts_as_spent(self) -> None:
        self._pool(J, P)
        _record(J, week=1.0)
        set_aside(P, SourceHealth.USAGE_WINDOW, now=NOW)

        assert paid_verdict(NOW).opens_metered is False

    def test_a_login_listed_twice_counts_once(self) -> None:
        self._pool(J, P, C)
        _record(J, week=1.0, organization="org-shared")
        _record(P, week=1.0, organization="org-shared")
        _record(C, week=1.0)

        assert len(paid_verdict(NOW).logins) == 2

    def test_nothing_recorded_answers_closed_without_reading_the_pool_rows(self) -> None:
        self._pool(J, P)

        verdict = paid_verdict(NOW)

        assert (verdict.logins, verdict.opens_metered) == ((), False)

    def test_the_reason_names_each_logins_state(self) -> None:
        self._pool(J, P)
        _record(J, week=0.3)
        _record(P, week=1.0)

        reason = paid_verdict(NOW).reason

        assert f"{J}: {LoginState.ROOM.value}" in reason
        assert f"{P}: {LoginState.SPENT.value}" in reason

    def test_the_outage_is_named_by_the_instant_the_last_login_went_out(self) -> None:
        self._pool(J, P)
        last_out = NOW + dt.timedelta(hours=1)
        AnthropicTokenUsage.objects.record(J, _reading(week=1.0, organization="org-j"), now=NOW)
        AnthropicTokenUsage.objects.record(P, _reading(week=1.0, organization="org-p"), now=last_out)

        assert paid_verdict(last_out).outage == f"since-{last_out.isoformat()}"


class TestAmbientLogin(PaidGateCase):
    def test_with_no_pool_and_no_token_a_metered_route_is_the_configured_one(self) -> None:
        verdict = paid_verdict(NOW)

        assert (verdict.no_login, verdict.opens_metered, verdict.every_login_out) == (True, True, False)
        assert verdict.reason == "no subscription login is configured"

    def test_the_one_ambient_login_is_spent_while_its_plan_window_is_open(self) -> None:
        UsageWindowState.record_limit(
            lane=TaskAttempt.Lane.SUBSCRIPTION,
            cause=ALL_ACCOUNTS_EXHAUSTED_CAUSE,
            resets_at=NOW + dt.timedelta(days=1),
            now=NOW,
        )

        verdict = paid_verdict(NOW)

        assert [login.account for login in verdict.logins] == [ENV_OAUTH_ACCOUNT]
        assert verdict.every_login_out is True

    def test_the_ambient_login_has_room_with_no_open_plan_window(self) -> None:
        verdict = paid_verdict(NOW)

        assert [login.state for login in verdict.logins] == [LoginState.ROOM]


class TestRereadLogins(PaidGateCase):
    def test_a_login_with_no_fresh_reading_is_read_again_while_another_is_out(self) -> None:
        self._pool(J, P)
        _record(P, week=1.0)
        prober = Mock(spec=AccountProber)
        prober.read.return_value = _reading(week=0.3, organization="org-j")

        reread_logins(NOW, prober=prober)

        assert [call.args[0] for call in prober.read.call_args_list] == [J]
        assert _states() == {J: LoginState.ROOM, P: LoginState.SPENT}

    def test_a_failed_read_starts_the_clock_the_verdict_waits_on(self) -> None:
        self._pool(J, P)
        _record(P, week=1.0)
        prober = Mock(spec=AccountProber)
        prober.read.return_value = None

        reread_logins(NOW, prober=prober)

        assert paid_verdict(NOW).opens_metered is False
        assert paid_verdict(LATER).opens_metered is True

    def test_nothing_is_read_while_no_login_is_out_or_unread(self) -> None:
        self._pool(J, P)
        _record(J, week=0.3)
        prober = Mock(spec=AccountProber)

        reread_logins(NOW + dt.timedelta(hours=1), prober=prober)

        prober.read.assert_not_called()

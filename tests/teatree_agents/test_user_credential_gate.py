"""Work started by a registered non-superuser rides that user's own AI credential, never the instance's."""

import os
from datetime import datetime, timedelta
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

import teatree.agents.harness as harness_mod
import teatree.agents.harness_dispatch as harness_dispatch_mod
from teatree.agents._runner_env import DispatchCredential
from teatree.agents.attempt_usage import AttemptUsage
from teatree.agents.credential_policy import SubscriptionFallback
from teatree.agents.harness import ClaudeSdkHarness, PydanticAiHarness
from teatree.agents.harness_dispatch import resolve_dispatch_harness
from teatree.agents.runner import _resolve_child_env_or_failure, run_agent
from teatree.agents.runner_preparation import _ChildEnvDispatch
from teatree.agents.skill_routing import clear_route_availability_cache
from teatree.agents.usage_window import LimitSignal, park_or_rotate_on_limit, record_park
from teatree.config import AgentHarnessProvider
from teatree.config.agent_spawn import AgentConfig, AgentRouteCandidate
from teatree.core.admission_governor import read_quota_signal
from teatree.core.factory import access_failure
from teatree.core.factory.report import ReportKind
from teatree.core.models import (
    LIMIT_PARKED_PREFIX,
    AgentAccountRouteAvailability,
    AgentRouteAvailability,
    AnthropicActivePick,
    AnthropicTokenUsage,
    ConfigSetting,
    KnownIssue,
    Mode,
    ModeOverride,
    OperatorIdentity,
    Session,
    Task,
    TaskAttempt,
    UsageWindowState,
)
from teatree.credential_config import PassPathSelector, TokenKind
from teatree.credential_health import RECHECK_EVERY, SourceHealth
from teatree.credential_readings import funded_reading, reading_from
from teatree.credential_recovery import set_account_aside
from teatree.dash import health_bands
from teatree.llm.anthropic_limits import LimitCause, LimitMatch
from teatree.llm.rate_limits import RateLimitProbeError, RateLimitSnapshot
from teatree.loops.usage_window_recovery import recover_windows
from teatree.paid_gate import ALL_ACCOUNTS_EXHAUSTED_CAUSE, every_login_out
from teatree.types import SkillMetadata
from teatree.utils import secrets as secret_facade
from teatree.utils.secrets import AccountPool, SourcedAccount, register_account_source, write_pass
from tests._credential_readings import IDLE_FIVE_HOUR, oauth_headers, reader_over
from tests.factories import planned_ticket
from tests.teatree_agents._route_fakes import CLAUDE_SDK, route_config, routed_by
from tests.teatree_agents._sdk_fake import (
    FakeHarnessSession,
    assistant_text,
    cli_api_error,
    fake_sdk,
    rate_limit_event,
    result_message,
    success_stream,
)

INSTANCE_SENTINEL = "instance-sentinel-token"
_ENVELOPE = {"summary": "ran", "files_modified": [{"path": "src/x.py", "action": "modified"}]}


class UserCredentialGateCase(TestCase):
    def setUp(self) -> None:
        environment = patch.dict(os.environ, {"CLAUDE_CODE_OAUTH_TOKEN": INSTANCE_SENTINEL})
        environment.start()
        self.addCleanup(environment.stop)
        self.alice = get_user_model().objects.create_user("alice", email="", password="unused")
        OperatorIdentity.objects.create(user=self.alice, platform="github", handle="alice")
        self.admin = get_user_model().objects.create_superuser("admin", email="", password="unused")
        OperatorIdentity.objects.create(user=self.admin, platform="github", handle="admin")
        self.own_accounts: dict[tuple[str, str], list[str]] = {}
        previous = secret_facade._account_slot.source
        register_account_source(self._accounts)
        self.addCleanup(setattr, secret_facade._account_slot, "source", previous)
        self.probe_answers: dict[str, dict[str, str]] = {}
        self.probed: list[str] = []
        answer = reader_over(self.probe_answers)

        def read(token: str, *, is_oauth: bool) -> RateLimitSnapshot:
            self.probed.append(token)
            return answer(token, is_oauth=is_oauth)

        probe = patch("teatree.credential_config.read_rate_limits", read)
        probe.start()
        self.addCleanup(probe.stop)

    def _accounts(self, kind: str, owner: str = "") -> list[SourcedAccount] | None:
        return (
            [SourcedAccount(path, AccountPool(kind, owner)) for path in self.own_accounts.get((owner, kind), [])]
            if owner
            else None
        )

    def _task(self, requester: str) -> Task:
        ticket = planned_ticket()
        if requester:
            ticket.record_requester(requester)
        return Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket, agent_id="agent-1"))

    def _give(self, person: str, kind: str, token: str) -> None:
        entry = f"anthropic/{person.partition(':')[2]}--own/{kind}"
        write_pass(entry, token)
        self.own_accounts.setdefault((person, kind), []).append(entry)

    def _give_alice(self, kind: str, token: str) -> None:
        self._give("github:alice", kind, token)

    def _give_alice_login(self, name: str, token: str) -> str:
        entry = f"anthropic/alice--{name}/oauth-token"
        write_pass(entry, token)
        self.own_accounts.setdefault(("github:alice", "oauth"), []).append(entry)
        return entry


def _record_week(account: str, week: float, *, status: str = "allowed") -> None:
    snapshot = RateLimitSnapshot.from_headers(oauth_headers(week, status=status, five_hour=IDLE_FIVE_HOUR))
    AnthropicTokenUsage.objects.record(account, reading_from(snapshot))


class TestAUserWithSeveralLogins(UserCredentialGateCase):
    def test_a_login_at_its_weekly_limit_is_passed_over_and_the_run_names_the_login_it_signed_with(self) -> None:
        spent = self._give_alice_login("spent", "alice-spent-token")
        fresh = self._give_alice_login("fresh", "alice-fresh-token")
        _record_week(spent, 1.0, status="rejected")
        self.probe_answers["alice-fresh-token"] = oauth_headers(0.2, five_hour=IDLE_FIVE_HOUR)

        with fake_sdk(success_stream(_ENVELOPE)) as sdk:
            attempt = run_agent(self._task("github:alice"), phase="coding", overlay_skill_metadata={})

        assert attempt.exit_code == 0, attempt.error
        assert sdk.last_options is not None
        assert sdk.last_options.env["CLAUDE_CODE_OAUTH_TOKEN"] == "alice-fresh-token"
        assert attempt.account == fresh

    def test_every_own_login_spent_parks_the_work_and_never_borrows_an_instance_login(self) -> None:
        instance = "anthropic/instance/oauth-token"
        write_pass(instance, "instance-pool-token")
        ConfigSetting.objects.set_value("anthropic_oauth_pass_paths", [instance])
        _record_week(instance, 0.1)
        spent = self._give_alice_login("spent", "alice-spent-token")
        _record_week(spent, 1.0, status="rejected")
        task = self._task("github:alice")

        with fake_sdk([]) as sdk:
            attempt = run_agent(task, phase="coding", overlay_skill_metadata={})

        task.refresh_from_db()
        assert attempt.error.startswith(LIMIT_PARKED_PREFIX), attempt.error
        assert task.status == Task.Status.PENDING
        assert sdk.last_options is None


INSTANCE_LOGIN = "anthropic/instance/oauth-token"
_ROUTE_SKILL = "ac-python"
_WEEKLY = LimitMatch(phrase="seven_day", cause=LimitCause.SUBSCRIPTION_WEEKLY)
_LOGIN_REFUSED = LimitMatch(phrase="oauth_org_not_allowed", cause=LimitCause.LOGIN_NOT_ALLOWED)
_NO_CREDIT = LimitMatch(phrase="out_of_credits", cause=LimitCause.API_CREDIT)
_ACCESS_DENIED = LimitMatch(phrase="authentication_error", cause=LimitCause.PROVIDER_ACCESS_DENIED)
_THROTTLED = LimitMatch(phrase="rate_limit_error", cause=LimitCause.RATE_LIMIT)
_LOGIN_REFUSED_RESULT = result_message(
    subtype="error_during_execution",
    is_error=True,
    result='API Error: 403 {"type":"error","error":{"type":"permission_error","details":'
    '{"error_code":"oauth_org_not_allowed"}}}',
    api_error_status=403,
)
_NO_CREDIT_RESULT = result_message(
    subtype="error_during_execution", is_error=True, result="The request failed: you are out of credits."
)


def _spent_until(reset: datetime) -> dict[str, str]:
    return {
        **oauth_headers(1.0, status="rejected", five_hour=IDLE_FIVE_HOUR),
        "anthropic-ratelimit-unified-7d-reset": str(int(reset.timestamp())),
    }


class PersonsPoolCase(UserCredentialGateCase):
    """The instance signs with one stored login, set free or spent against the person's own in each test."""

    def setUp(self) -> None:
        super().setUp()
        os.environ.pop("CLAUDE_CODE_OAUTH_TOKEN")
        write_pass(INSTANCE_LOGIN, "instance-pool-token")
        ConfigSetting.objects.set_value("anthropic_oauth_pass_paths", [INSTANCE_LOGIN])
        self.task = self._task("github:alice")
        self.scope = self.task.ticket.overlay or ""
        self.now = timezone.now()
        self.reset = (self.now + timedelta(days=2)).replace(microsecond=0)
        AnthropicActivePick.objects.set_pick("oauth", self.scope, INSTANCE_LOGIN)
        self.instance_pick: str | None = INSTANCE_LOGIN
        notice = patch("teatree.agents.usage_window.notify_user")
        self.notify: MagicMock = notice.start()
        self.addCleanup(notice.stop)

    def _login(self, entry: str, token: str, *, spent: bool) -> str:
        headers = _spent_until(self.reset) if spent else oauth_headers(0.2, five_hour=IDLE_FIVE_HOUR)
        self.probe_answers[token] = headers
        AnthropicTokenUsage.objects.record(entry, reading_from(RateLimitSnapshot.from_headers(headers)))
        return entry

    def _instance(self, *, spent: bool) -> None:
        self._login(INSTANCE_LOGIN, "instance-pool-token", spent=spent)
        self.instance_pick = AnthropicActivePick.objects.pick_for("oauth", self.scope)

    def _alice(self, name: str, *, spent: bool) -> str:
        token = f"alice-{name}-token"
        return self._login(self._give_alice_login(name, token), token, spent=spent)

    def _parked_until(self) -> datetime:
        self.task.refresh_from_db()
        assert self.task.status == Task.Status.PENDING
        assert self.task.not_before is not None
        return self.task.not_before

    def _assert_the_instance_is_untouched(self) -> None:
        assert not UsageWindowState.objects.exists(), "a person's limit parks no instance lane"
        assert not ModeOverride.objects.exists(), "a person's limit engages no instance preset"
        assert AnthropicActivePick.objects.pick_for("oauth", self.scope) == self.instance_pick
        self.notify.assert_not_called()


class TestALimitOnAPersonsOwnLoginStaysInTheirPool(PersonsPoolCase):
    def _limit(
        self, match: LimitMatch, *, account: str, lane: str = TaskAttempt.Lane.SUBSCRIPTION, reported: bool = True
    ) -> TaskAttempt | None:
        Task.objects.filter(pk=self.task.pk).update(
            status=Task.Status.CLAIMED, claimed_by="worker-1", claimed_by_session="run-1", claimed_at=self.now
        )
        self.task.refresh_from_db()
        signal = LimitSignal(
            sdk_resets_at=int(self.reset.timestamp()) if reported else None,
            usage=AttemptUsage(account=account),
            account=account,
        )
        return park_or_rotate_on_limit(self.task, match, lane=lane, now=self.now, signal=signal)

    def test_the_same_spent_pool_on_instance_work_parks_the_lane_and_announces_it(self) -> None:
        self._instance(spent=True)

        with fake_sdk([]):
            run_agent(self._task(""), phase="coding", overlay_skill_metadata={})

        assert UsageWindowState.objects.exists()
        self.notify.assert_called()

    def test_every_own_login_spent_before_the_run_parks_only_the_task_until_its_reset(self) -> None:
        self._instance(spent=True)
        self._alice("spent", spent=True)

        with fake_sdk([]) as sdk:
            attempt = run_agent(self.task, phase="coding", overlay_skill_metadata={})

        assert attempt.error.startswith(LIMIT_PARKED_PREFIX), attempt.error
        assert sdk.last_options is None
        assert self._parked_until() == self.reset
        self._assert_the_instance_is_untouched()

    def test_a_weekly_limit_with_another_own_login_free_requeues_onto_it(self) -> None:
        self._instance(spent=True)
        spent = self._alice("spent", spent=True)
        self._alice("fresh", spent=False)

        assert self._limit(_WEEKLY, account=spent) is not None
        assert self._parked_until() <= self.now, "another own login is free, so the work moves at once"
        self._assert_the_instance_is_untouched()

    def test_a_weekly_limit_with_every_own_login_spent_parks_only_the_task_until_its_reset(self) -> None:
        self._instance(spent=True)
        spent = self._alice("spent", spent=True)

        parked = self._limit(_WEEKLY, account=spent)

        assert parked is not None
        assert parked.error.startswith(LIMIT_PARKED_PREFIX), parked.error
        assert self._parked_until() == self.reset
        self._assert_the_instance_is_untouched()

    def test_an_instance_window_clearing_early_leaves_the_persons_parked_work_waiting_for_its_reset(self) -> None:
        self._instance(spent=True)
        self._limit(_WEEKLY, account=self._alice("spent", spent=True))
        UsageWindowState.record_limit(
            lane=TaskAttempt.Lane.SUBSCRIPTION,
            cause=LimitCause.SUBSCRIPTION_WEEKLY.value,
            resets_at=self.now + timedelta(days=3),
        )
        self._instance(spent=False)

        recover_windows(timezone.now())

        assert not UsageWindowState.objects.active().exists(), "the instance login reads healthy, so its window clears"
        assert self._parked_until() == self.reset

    def test_a_rate_limit_on_an_own_login_parks_only_the_task_and_keeps_its_cause(self) -> None:
        self._instance(spent=True)
        busy = self._alice("busy", spent=False)

        parked = self._limit(_THROTTLED, account=busy, reported=False)

        assert parked is not None
        assert parked.error.startswith(f"{LIMIT_PARKED_PREFIX}{LimitCause.RATE_LIMIT.value}:"), parked.error
        assert self._parked_until() > self.now
        self._assert_the_instance_is_untouched()

    def test_a_refused_own_login_with_the_persons_other_login_spent_parks_only_the_task(self) -> None:
        self._instance(spent=False)
        refused = self._alice("refused", spent=False)
        self._alice("spent", spent=True)

        assert self._limit(_LOGIN_REFUSED, account=refused, reported=False) is not None
        assert self._parked_until() > self.now, "the free instance login is not the person's to move onto"
        assert self.task.attempts.refused_logins() == frozenset({refused})
        self._assert_the_instance_is_untouched()

    def test_a_refused_own_login_with_the_persons_other_login_free_requeues_onto_it(self) -> None:
        self._instance(spent=True)
        refused = self._alice("refused", spent=False)
        self._alice("fresh", spent=False)

        assert self._limit(_LOGIN_REFUSED, account=refused, reported=False) is not None
        assert self._parked_until() <= self.now
        self._assert_the_instance_is_untouched()

    def test_an_own_login_refusing_its_credential_is_set_aside_and_the_work_moves_to_the_persons_other(self) -> None:
        self._instance(spent=True)
        revoked = self._alice("revoked", spent=False)
        self._alice("fresh", spent=False)

        assert self._limit(_ACCESS_DENIED, account=revoked, reported=False) is not None
        assert self._parked_until() <= self.now
        assert AnthropicTokenUsage.objects.get(pass_path=revoked).is_ruled_out(self.now)
        self._assert_the_instance_is_untouched()

    def test_a_limit_with_no_signer_probes_and_reselects_only_the_persons_own_logins(self) -> None:
        self._instance(spent=True)
        self._alice("fresh", spent=False)
        PassPathSelector().select(TokenKind.OAUTH, self.scope, owner="github:alice")
        self.probed.clear()

        assert self._limit(_WEEKLY, account="") is not None
        assert "instance-pool-token" not in self.probed, self.probed
        assert self._parked_until() == self.reset
        assert not SubscriptionFallback(self.now).parked_tasks().filter(pk=self.task.pk).exists()
        self._assert_the_instance_is_untouched()

    def test_a_limit_with_no_signer_and_no_own_pick_waits_for_its_reset_and_probes_nothing(self) -> None:
        self._instance(spent=False)
        self._alice("fresh", spent=False)
        self.probed.clear()

        assert self._limit(_WEEKLY, account="") is not None
        assert self.probed == []
        assert self._parked_until() == self.reset
        self._assert_the_instance_is_untouched()

    def test_a_weekly_limit_with_no_instance_login_rotates_onto_the_persons_other_login(self) -> None:
        ConfigSetting.objects.set_value("anthropic_oauth_pass_paths", [])
        signing = self._alice("signing", spent=False)
        self._alice("other", spent=False)
        AnthropicActivePick.objects.set_pick("oauth", PassPathSelector.pick_scope(self.scope, "github:alice"), signing)
        self.probe_answers["alice-signing-token"] = _spent_until(self.reset)
        weekly = [
            assistant_text("working"),
            rate_limit_event("seven_day"),
            result_message(subtype="error_during_execution", is_error=True, result="The run could not complete."),
        ]

        with fake_sdk(weekly):
            attempt = run_agent(self.task, phase="coding", overlay_skill_metadata={})

        assert self._parked_until() <= timezone.now(), attempt.error

    def test_a_refusal_of_a_persons_key_fails_the_run_and_sets_nothing_aside(self) -> None:
        ConfigSetting.objects.set_value("agent_harness_provider", AgentHarnessProvider.SUBSCRIPTION_THEN_API_KEY.value)
        self._instance(spent=True)
        self._give_alice("api_key", "alice-metered-key")
        key = "anthropic/alice--own/api_key"

        for refusal in (_NO_CREDIT, _ACCESS_DENIED):
            with self.subTest(cause=refusal.cause):
                parked = self._limit(refusal, account=key, lane=TaskAttempt.Lane.METERED, reported=False)

                assert parked is None, "nothing rotates and no wait mends a person's key; the approver is told"
                assert not any(row.is_ruled_out(self.now) for row in AnthropicTokenUsage.objects.filter(pass_path=key))
        self._assert_the_instance_is_untouched()


class TestAPersonsRunIsJudgedOnTheirOwnPool(PersonsPoolCase):
    def _instance_window(self, resets_at: datetime) -> None:
        UsageWindowState.record_limit(
            lane=TaskAttempt.Lane.SUBSCRIPTION, cause=ALL_ACCOUNTS_EXHAUSTED_CAUSE, resets_at=resets_at, now=self.now
        )

    def test_a_free_own_login_dispatches_while_an_instance_window_covers_the_lane(self) -> None:
        self._instance(spent=True)
        self._alice("fresh", spent=False)
        self._instance_window(self.reset)

        with fake_sdk(success_stream(_ENVELOPE)) as sdk:
            attempt = run_agent(self.task, phase="coding", overlay_skill_metadata={})

        assert sdk.last_options is not None, attempt.error
        assert sdk.last_options.env["CLAUDE_CODE_OAUTH_TOKEN"] == "alice-fresh-token"

    def test_with_every_own_login_spent_the_work_waits_for_its_own_reset_not_the_instance_window(self) -> None:
        self._instance(spent=True)
        self._alice("spent", spent=True)
        self._instance_window(self.reset + timedelta(days=1))

        with fake_sdk([]) as sdk:
            attempt = run_agent(self.task, phase="coding", overlay_skill_metadata={})

        assert sdk.last_options is None
        assert self._parked_until() == self.reset, attempt.error

    def test_a_persons_login_reading_leaves_the_instance_quota_signal_alone(self) -> None:
        _record_week(INSTANCE_LOGIN, 0.95)
        _record_week(self._give_alice_login("fresh", "alice-fresh-token"), 0.1)

        assert read_quota_signal().weekly_utilization == pytest.approx(0.95)

    def _remove_the_personal_login_after_its_reading(self) -> None:
        _record_week(INSTANCE_LOGIN, 0.95)
        _record_week(self._give_alice_login("fresh", "personal-value"), 0.1)
        self.own_accounts.clear()

    def test_the_pace_brake_uses_the_instance_login_after_a_personal_login_is_removed(self) -> None:
        self._remove_the_personal_login_after_its_reading()
        assert read_quota_signal().weekly_utilization == pytest.approx(0.95)

    def _record_the_instance_login_and_key(self) -> None:
        _record_week(INSTANCE_LOGIN, 0.95)
        key = "model/api-key"
        ConfigSetting.objects.set_value("anthropic_api_key_pass_paths", [key])
        AnthropicTokenUsage.objects.record(key, funded_reading())

    def test_a_funded_key_does_not_change_the_subscription_pace_brake(self) -> None:
        self._record_the_instance_login_and_key()
        assert read_quota_signal().weekly_utilization == pytest.approx(0.95)

    def test_the_capacity_band_does_not_list_a_funded_key_as_a_login(self) -> None:
        self._record_the_instance_login_and_key()
        assert {account.pass_path for account in health_bands.build_health_view().capacity.accounts} == {INSTANCE_LOGIN}

    def test_the_capacity_band_omits_the_removed_login(self) -> None:
        self._remove_the_personal_login_after_its_reading()
        assert {account.pass_path for account in health_bands.build_health_view().capacity.accounts} == {INSTANCE_LOGIN}

    def test_a_personal_park_creates_no_approver_issue_or_notification(self) -> None:
        self._instance(spent=False)
        self._alice("only", spent=True)
        with patch.object(access_failure, "notify_user_outcome") as notice, fake_sdk([]):
            run_agent(self.task, phase="coding", overlay_skill_metadata={})
        assert self._parked_until() == self.reset
        assert not KnownIssue.objects.filter(kind=ReportKind.ACCESS_REFUSED).exists()
        notice.assert_not_called()
        self._assert_the_instance_is_untouched()

    def test_the_capacity_band_lists_only_the_logins_instance_work_rides(self) -> None:
        _record_week(INSTANCE_LOGIN, 0.95)
        _record_week(self._give_alice_login("fresh", "alice-fresh-token"), 0.1)

        listed = {account.pass_path for account in health_bands.build_health_view().capacity.accounts}

        assert listed == {INSTANCE_LOGIN}

    def test_a_persons_run_on_their_own_key_sends_no_every_login_out_notice(self) -> None:
        ConfigSetting.objects.set_value("agent_harness_provider", AgentHarnessProvider.API_KEY.value)
        self._instance(spent=True)
        self._give_alice("api_key", "alice-metered-key")
        assert every_login_out(), "the instance's every-login-out notice would go out for instance work"

        with fake_sdk(success_stream(_ENVELOPE)), patch("teatree.agents.runner.notify_user") as notice:
            attempt = run_agent(self.task, phase="coding", overlay_skill_metadata={})

        assert attempt.exit_code == 0, attempt.error
        notice.assert_not_called()


class TestARoutedRunOnAPersonsOwnCredential(PersonsPoolCase):
    def _route(self, *runs: list[Any], task: Task | None = None) -> list[str]:
        signed: list[str] = []

        def make_client(*, options: Any = None, **_: object) -> FakeHarnessSession:
            signed.append(options.env.get("CLAUDE_CODE_OAUTH_TOKEN") or options.env.get("ANTHROPIC_API_KEY", ""))
            return FakeHarnessSession(runs[min(len(signed), len(runs)) - 1])

        with (
            fake_sdk(runs[0]),
            routed_by(route_config(_ROUTE_SKILL, CLAUDE_SDK)),
            patch("teatree.agents.runner_skill_staging.resolve_skill_bundle", return_value=[_ROUTE_SKILL]),
            patch.object(Task, "renew_lease", lambda self, **_kw: None),
            patch.object(harness_mod, "ClaudeSDKClient", make_client),
        ):
            run_agent(task or self.task, phase="coding", overlay_skill_metadata=SkillMetadata())
        return signed

    def _route_holds(self) -> list[str]:
        return [
            reason
            for store in (AgentRouteAvailability, AgentAccountRouteAvailability)
            for reason in store.objects.exclude(unavailable_reason="").values_list("unavailable_reason", flat=True)
        ]

    def test_a_refusal_of_the_persons_only_login_parks_the_work_while_an_instance_login_is_free(self) -> None:
        self._instance(spent=False)
        self._alice("only", spent=False)
        refused = [_LOGIN_REFUSED_RESULT]

        signed = self._route(refused, refused, refused, success_stream(_ENVELOPE))

        assert set(signed) == {"alice-only-token"}
        assert len(signed) <= 2, "no login of the person's own pool is left, so the run is not dispatched again"
        assert self._parked_until() > timezone.now()

    def test_a_refusal_of_the_persons_only_login_on_a_route_leaves_instance_work_on_the_instance_login(self) -> None:
        self._instance(spent=False)
        self._alice("only", spent=False)
        refused = [_LOGIN_REFUSED_RESULT]
        self._route(refused, refused, refused, success_stream(_ENVELOPE))

        signed = self._route(success_stream(_ENVELOPE), task=self._task(""))

        assert signed == ["instance-pool-token"]
        assert self._route_holds() == [], "a person's refused login holds no route candidate of the overlay"

    def test_a_credit_refusal_of_the_persons_key_on_a_route_fails_the_run_and_holds_nothing(self) -> None:
        ConfigSetting.objects.set_value("agent_harness_provider", AgentHarnessProvider.API_KEY.value)
        self._give_alice("api_key", "alice-metered-key")
        refused = [cli_api_error(str(_NO_CREDIT_RESULT.result), "billing_error"), _NO_CREDIT_RESULT]

        signed = self._route(refused, refused, refused, success_stream(_ENVELOPE))

        assert signed == ["alice-metered-key"]
        self.task.refresh_from_db()
        assert self.task.status == Task.Status.FAILED, (self.task.status, self.task.not_before)
        assert self._route_holds() == []
        key = "anthropic/alice--own/api_key"
        assert not any(row.is_ruled_out(timezone.now()) for row in AnthropicTokenUsage.objects.filter(pass_path=key))
        told = KnownIssue.objects.filter(kind=ReportKind.ACCESS_REFUSED).values_list("summary", flat=True)
        assert any("that run failed" in summary for summary in told), list(told)

    def test_an_http_rate_limit_leaves_the_route_ready_for_instance_work(self) -> None:
        self._instance(spent=False)
        self._alice("only", spent=False)
        refused = result_message(
            subtype="error_during_execution", is_error=True, result="try later", api_error_status=429
        )
        self._route([refused])
        assert self._route(success_stream(_ENVELOPE), task=self._task("")) == ["instance-pool-token"]
        assert self._route_holds() == []

    def test_an_instance_http_rate_limit_leaves_the_route_ready_for_a_person(self) -> None:
        self._instance(spent=False)
        self._alice("only", spent=False)
        refused = result_message(
            subtype="error_during_execution", is_error=True, result="try later", api_error_status=429
        )
        instance = self._task("")
        assert self._route([refused], task=instance) == ["instance-pool-token"]
        assert "api_error_status=429" in self._route_holds()
        clear_route_availability_cache()
        assert self._route(success_stream(_ENVELOPE), task=self.task) == ["alice-only-token"]
        assert self._route(success_stream(_ENVELOPE), task=self._task("")) == []

    def test_removing_the_signing_key_during_the_run_preserves_its_owner(self) -> None:
        self._instance(spent=False)
        self._give("github:admin", "api_key", "sample-key")
        task = self._task("github:admin")
        ConfigSetting.objects.set_value("agent_harness_provider", AgentHarnessProvider.API_KEY.value)
        response = result_message(
            subtype="error_during_execution", is_error=True, result="access denied", api_error_status=403
        )

        def unplug(*, options: Any, **_: object) -> FakeHarnessSession:
            assert options.env["ANTHROPIC_API_KEY"] == "sample-key"
            self.own_accounts.clear()
            return FakeHarnessSession([response])

        with fake_sdk([response]), patch.object(harness_mod, "ClaudeSDKClient", unplug):
            attempt = run_agent(task, phase="coding", overlay_skill_metadata={})
        task.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert (attempt.account_owner, attempt.account_kind) == ("github:admin", "api_key")
        assert not any(
            row.is_ruled_out(self.now) for row in AnthropicTokenUsage.objects.filter(pass_path=attempt.account)
        )
        self._assert_the_instance_is_untouched()

    def test_a_free_own_login_dispatches_on_a_route_while_an_instance_window_covers_the_lane(self) -> None:
        self._instance(spent=True)
        self._alice("fresh", spent=False)
        UsageWindowState.record_limit(
            lane=TaskAttempt.Lane.SUBSCRIPTION, cause=ALL_ACCOUNTS_EXHAUSTED_CAUSE, resets_at=self.reset, now=self.now
        )

        signed = self._route(success_stream(_ENVELOPE))

        assert signed == ["alice-fresh-token"]


class TestWorkParkedOnAPersonsHeldLogins(PersonsPoolCase):
    def _park_behind_a_held_login(self) -> str:
        revoked = self._alice("revoked", spent=False)
        set_account_aside(revoked, SourceHealth.INVALID, now=self.now)
        with fake_sdk([]) as sdk:
            run_agent(self.task, phase="coding", overlay_skill_metadata={})
        assert sdk.last_options is None
        assert self._parked_until() > timezone.now()
        return revoked

    def test_resumes_once_the_person_saves_a_new_credential_for_the_login(self) -> None:
        self._instance(spent=True)
        revoked = self._park_behind_a_held_login()
        write_pass(revoked, "alice-renewed-token")

        recover_windows(timezone.now())

        self.task.refresh_from_db()
        assert self.task.not_before is None

    def test_removing_the_last_login_keeps_the_personal_park(self) -> None:
        self._instance(spent=False)
        self._park_behind_a_held_login()
        deadline = self._parked_until()
        self.own_accounts.clear()
        recover_windows(timezone.now())
        assert self._parked_until() == deadline

    def test_a_listed_login_whose_value_is_missing_keeps_the_personal_park(self) -> None:
        self._instance(spent=False)
        self._park_behind_a_held_login()
        deadline = self._parked_until()
        self.own_accounts["github:alice", "oauth"].append("anthropic/alice--unsaved/oauth-token")

        recover_windows(timezone.now())

        assert self._parked_until() == deadline

    def test_a_listed_login_with_a_saved_value_releases_the_personal_park(self) -> None:
        self._instance(spent=False)
        self._park_behind_a_held_login()
        self._give_alice_login("replacement", "alice-replacement-token")

        recover_windows(timezone.now())

        self.task.refresh_from_db()
        assert self.task.not_before is None

    def test_a_listed_key_whose_value_is_missing_keeps_the_personal_park_without_a_billed_probe(self) -> None:
        self._instance(spent=False)
        ConfigSetting.objects.set_value("agent_harness_provider", AgentHarnessProvider.API_KEY.value)
        self._give_alice("api_key", "alice-metered-key")
        set_account_aside("anthropic/alice--own/api_key", SourceHealth.CREDIT_EXHAUSTED, now=self.now)
        with fake_sdk([]) as sdk:
            run_agent(self.task, phase="coding", overlay_skill_metadata={})
        assert sdk.last_options is None
        deadline = self._parked_until()
        self.own_accounts["github:alice", "api_key"].append("anthropic/alice--unsaved/api_key")

        with patch("teatree.credential_recovery.read_api_key_status") as read:
            recover_windows(timezone.now())

        read.assert_not_called()
        assert self._parked_until() == deadline

    def test_personal_recovery_keeps_an_active_instance_outage(self) -> None:
        self._instance(spent=True)
        key = self._park_behind_a_held_login()
        UsageWindowState.record_limit(
            lane=TaskAttempt.Lane.SUBSCRIPTION, cause="rate_limit", resets_at=self.reset, now=self.now
        )
        Mode.objects.get_or_create(name="token-outage")
        ModeOverride.objects.auto_engage_token_outage(resets_at=self.reset)
        write_pass(key, "renewed")
        recover_windows(timezone.now())
        self.task.refresh_from_db()
        assert self.task.not_before is None
        assert UsageWindowState.objects.active().exists()
        assert ModeOverride.objects.current() is not None

    def _replace_park_during_eligibility_read(self, *, change_attempt: bool) -> None:
        self._instance(spent=False)
        key = self._park_behind_a_held_login()
        original = self._parked_until()
        deadline = original if change_attempt else original + timedelta(days=1)
        write_pass(key, "renewed")

        def newer_park(kind: TokenKind, owner: str, *, now: datetime) -> bool:
            if change_attempt:
                TaskAttempt.objects.create(task=self.task, error="newer park", ended_at=now)
            else:
                Task.objects.filter(pk=self.task.pk).update(not_before=deadline)
            return True

        with patch("teatree.agents.credential_policy.own_pool_can_serve", newer_park):
            recover_windows(timezone.now())
        assert self._parked_until() == deadline

    def test_a_newer_attempt_with_the_same_deadline_keeps_its_park(self) -> None:
        self._replace_park_during_eligibility_read(change_attempt=True)

    def test_a_newer_deadline_for_the_same_attempt_keeps_its_park(self) -> None:
        self._replace_park_during_eligibility_read(change_attempt=False)

    def test_a_repeated_park_with_the_same_attempt_and_deadline_keeps_its_park(self) -> None:
        self._instance(spent=False)
        key = self._park_behind_a_held_login()
        original = self.task.attempts.latest("pk")
        deadline = self._parked_until()
        write_pass(key, "renewed")

        def repark(kind: TokenKind, owner: str, *, now: datetime) -> bool:
            repeated = record_park(self.task, reason=original.error, not_before=deadline)
            assert repeated.pk == original.pk
            assert repeated.park_repeats == original.park_repeats + 1
            return True

        with patch("teatree.agents.credential_policy.own_pool_can_serve", repark):
            recover_windows(timezone.now())

        assert self._parked_until() == deadline

    def test_stays_parked_while_only_the_instance_pool_recovers(self) -> None:
        self._instance(spent=True)
        self._park_behind_a_held_login()
        self._instance(spent=False)

        recover_windows(timezone.now())

        assert self._parked_until() > timezone.now()

    def test_a_held_own_login_is_offered_again_once_it_changes_while_the_work_waits_on_another_reset(self) -> None:
        revoked = self._alice("revoked", spent=False)
        set_account_aside(revoked, SourceHealth.INVALID, now=self.now)
        self._alice("spent", spent=True)
        with fake_sdk([]) as sdk:
            run_agent(self.task, phase="coding", overlay_skill_metadata={})
        assert sdk.last_options is None
        assert self._parked_until() == self.reset
        write_pass(revoked, "alice-renewed-token")

        recover_windows(timezone.now())

        assert not AnthropicTokenUsage.objects.get(pass_path=revoked).is_ruled_out(timezone.now())

    def test_a_held_own_key_is_never_probed_and_is_offered_again_once_it_changes(self) -> None:
        self._instance(spent=True)
        self._give_alice("api_key", "alice-metered-key")
        key = "anthropic/alice--own/api_key"
        set_account_aside(key, SourceHealth.CREDIT_EXHAUSTED, now=self.now)
        later = self.now + RECHECK_EVERY + timedelta(minutes=1)

        with patch(
            "teatree.credential_recovery.read_api_key_status", side_effect=RateLimitProbeError("billed")
        ) as read:
            recover_windows(later)
            assert AnthropicTokenUsage.objects.get(pass_path=key).is_ruled_out(later)
            write_pass(key, "alice-topped-up-key")
            recover_windows(later)

        read.assert_not_called()
        assert not AnthropicTokenUsage.objects.get(pass_path=key).is_ruled_out(later)


class TestAUserWithoutACredential(UserCredentialGateCase):
    def test_the_run_fails_before_any_harness_opens_and_says_the_instance_is_not_used(self) -> None:
        with fake_sdk([]) as sdk, patch("teatree.agents._runner_env.resolve_subscription_credential") as instance:
            attempt = run_agent(self._task("github:alice"), phase="coding", overlay_skill_metadata={})

        assert attempt.exit_code == 1
        assert "github:alice" in attempt.error
        assert "instance credential is not used" in attempt.error
        assert sdk.last_options is None
        instance.assert_not_called()

    def test_a_deactivated_user_is_still_refused_rather_than_falling_to_the_instance(self) -> None:
        get_user_model().objects.filter(pk=self.alice.pk).update(is_active=False)
        with fake_sdk([]) as sdk:
            attempt = run_agent(self._task("github:alice"), phase="coding", overlay_skill_metadata={})

        assert attempt.exit_code == 1
        assert sdk.last_options is None


class TestAUserWithACredential(UserCredentialGateCase):
    def test_the_child_env_carries_the_users_token_and_never_the_instances(self) -> None:
        self._give_alice("oauth", "alice-oauth-token")
        with fake_sdk(success_stream(_ENVELOPE)) as sdk:
            attempt = run_agent(self._task("github:alice"), phase="coding", overlay_skill_metadata={})

        env = sdk.last_options.env
        assert attempt.exit_code == 0
        assert env["CLAUDE_CODE_OAUTH_TOKEN"] == "alice-oauth-token"
        assert env["ANTHROPIC_API_KEY"] == ""
        assert INSTANCE_SENTINEL not in env.values()

    def test_the_composite_keeps_personal_oauth_when_only_instance_plans_are_exhausted(self) -> None:
        ConfigSetting.objects.set_value("agent_harness_provider", "subscription_then_api_key")
        path = "anthropic/instance/oauth"
        ConfigSetting.objects.set_value("anthropic_oauth_pass_paths", [path])
        reading = reading_from(
            RateLimitSnapshot.from_headers(oauth_headers(1.0, status="rejected", five_hour=IDLE_FIVE_HOUR))
        )
        for account in PassPathSelector.pool(TokenKind.OAUTH):
            AnthropicTokenUsage.objects.record(account, reading)
        assert every_login_out()
        self._give_alice("oauth", "alice-oauth-token")
        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "instance-metered-key"}):
            for has_personal_api in (False, True):
                if has_personal_api:
                    self._give_alice("api_key", "alice-metered-key")
                with self.subTest(has_personal_api=has_personal_api), fake_sdk(success_stream(_ENVELOPE)) as sdk:
                    attempt = run_agent(self._task("github:alice"), phase="coding", overlay_skill_metadata={})

                    assert attempt.exit_code == 0, attempt.error
                    assert sdk.last_options is not None
                    assert sdk.last_options.env["CLAUDE_CODE_OAUTH_TOKEN"] == "alice-oauth-token"
                    assert sdk.last_options.env["ANTHROPIC_API_KEY"] == ""
                    assert INSTANCE_SENTINEL not in sdk.last_options.env.values()
                    assert "instance-metered-key" not in sdk.last_options.env.values()

    def test_the_composite_keeps_personal_oauth_when_the_instance_has_no_login(self) -> None:
        ConfigSetting.objects.set_value("agent_harness_provider", "subscription_then_api_key")
        self._give_alice("oauth", "alice-oauth-token")
        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "instance-metered-key"}):
            os.environ.pop("CLAUDE_CODE_OAUTH_TOKEN")
            with fake_sdk(success_stream(_ENVELOPE)) as sdk:
                attempt = run_agent(self._task("github:alice"), phase="coding", overlay_skill_metadata={})

        assert attempt.exit_code == 0, attempt.error
        assert sdk.last_options is not None
        assert sdk.last_options.env["CLAUDE_CODE_OAUTH_TOKEN"] == "alice-oauth-token"
        assert sdk.last_options.env["ANTHROPIC_API_KEY"] == ""
        assert "instance-metered-key" not in sdk.last_options.env.values()

    def test_an_api_key_user_masks_the_inherited_instance_oauth_token(self) -> None:
        self._give_alice("api_key", "alice-metered-key")
        with patch("teatree.agents.runner_preparation.shutil.which", return_value="/usr/bin/claude"):
            credential = _resolve_child_env_or_failure(
                self._task("github:alice"), ClaudeSdkHarness(), AgentHarnessProvider.API_KEY
            )

        assert isinstance(credential, DispatchCredential)
        assert credential.env is not None
        assert credential.env["ANTHROPIC_API_KEY"] == "alice-metered-key"
        assert credential.env["CLAUDE_CODE_OAUTH_TOKEN"] == ""
        assert credential.account == "anthropic/alice--own/api_key"
        assert INSTANCE_SENTINEL not in credential.env.values()

    def test_the_pinned_provider_chooses_the_kind_when_the_user_has_both(self) -> None:
        self._give_alice("oauth", "alice-oauth-token")
        self._give_alice("api_key", "alice-metered-key")
        task = self._task("github:alice")
        with patch("teatree.agents.runner_preparation.shutil.which", return_value="/usr/bin/claude"):
            metered = _resolve_child_env_or_failure(task, ClaudeSdkHarness(), AgentHarnessProvider.API_KEY)
            plan = _resolve_child_env_or_failure(task, ClaudeSdkHarness(), AgentHarnessProvider.SUBSCRIPTION_OAUTH)

        assert isinstance(metered, DispatchCredential)
        assert isinstance(plan, DispatchCredential)
        assert metered.env is not None
        assert plan.env is not None
        assert (metered.env["ANTHROPIC_API_KEY"], metered.env["CLAUDE_CODE_OAUTH_TOKEN"]) == ("alice-metered-key", "")
        assert (plan.env["CLAUDE_CODE_OAUTH_TOKEN"], plan.env["ANTHROPIC_API_KEY"]) == ("alice-oauth-token", "")

    def test_the_wrong_kind_for_the_pinned_provider_is_refused_by_kind_not_served_by_the_instance(self) -> None:
        self._give_alice("api_key", "alice-metered-key")
        with patch("teatree.agents.runner_preparation.shutil.which", return_value="/usr/bin/claude"):
            outcome = _resolve_child_env_or_failure(
                self._task("github:alice"), ClaudeSdkHarness(), AgentHarnessProvider.SUBSCRIPTION_OAUTH
            )

        assert isinstance(outcome, TaskAttempt)
        assert "oauth" in outcome.error
        assert INSTANCE_SENTINEL not in outcome.error

    def test_a_harness_that_cannot_carry_the_users_credential_is_a_terminal_refusal_even_as_a_candidate(self) -> None:
        self._give_alice("oauth", "alice-oauth-token")
        task = self._task("github:alice")
        for context in (_ChildEnvDispatch(), _ChildEnvDispatch(route_candidate=True)):
            with self.subTest(route_candidate=context.route_candidate):
                outcome = _resolve_child_env_or_failure(task, PydanticAiHarness(phase="coding"), None, context=context)
                assert isinstance(outcome, TaskAttempt)
                assert "harness" in outcome.error


class TestAMeteredPinForTheInstallation(UserCredentialGateCase):
    def test_a_user_who_stored_only_an_api_key_runs_on_it_while_an_instance_login_can_serve(self) -> None:
        ConfigSetting.objects.set_value("agent_harness_provider", "api_key")
        self._give_alice("api_key", "alice-metered-key")

        with fake_sdk(success_stream(_ENVELOPE)) as sdk:
            attempt = run_agent(self._task("github:alice"), phase="coding", overlay_skill_metadata={})

        assert attempt.exit_code == 0
        assert sdk.last_options is not None
        env = sdk.last_options.env
        assert env["ANTHROPIC_API_KEY"] == "alice-metered-key"
        assert INSTANCE_SENTINEL not in env.values()

    def test_a_route_candidate_of_a_users_work_keeps_the_pin_and_so_the_users_key(self) -> None:
        ConfigSetting.objects.set_value("agent_harness_provider", "api_key")
        routes = AgentConfig(skill_models={"route-skill": (AgentRouteCandidate("claude_sdk", "claude-opus-5-5"),)})
        task = self._task("github:alice")

        with patch.object(harness_dispatch_mod, "resolve_agent_config", return_value=routes):
            dispatch = resolve_dispatch_harness(task, phase="coding", skills=["route-skill"])

        assert (dispatch.route_candidate_index, dispatch.provider) == (0, AgentHarnessProvider.API_KEY)

    def test_instance_work_under_the_pin_rides_the_instance_login(self) -> None:
        ConfigSetting.objects.set_value("agent_harness_provider", "api_key")

        with fake_sdk(success_stream(_ENVELOPE)) as sdk:
            attempt = run_agent(self._task(""), phase="coding", overlay_skill_metadata={})

        assert attempt.exit_code == 0
        assert sdk.last_options is not None
        assert sdk.last_options.env["CLAUDE_CODE_OAUTH_TOKEN"] == INSTANCE_SENTINEL


class TestInstanceWorkIsUnchanged(UserCredentialGateCase):
    def test_a_displaced_run_cannot_pin_the_successors_pool(self) -> None:
        task = self._task("github:admin")
        task.claim(claimed_by="worker-a", claimed_by_session="run-a")

        def claim_changes_during_enrollment(_owner: str) -> bool:
            Task.objects.filter(pk=task.pk, claimed_by_session="run-a").update(
                claimed_by="worker-b", claimed_by_session="run-b", claimed_at=timezone.now()
            )
            return True

        with (
            fake_sdk(success_stream(_ENVELOPE)) as sdk,
            patch("teatree.agents.credential_owner.account_owner_enrolled", claim_changes_during_enrollment),
        ):
            run_agent(task, phase="coding", overlay_skill_metadata={})

        task.refresh_from_db()
        assert task.claimed_by_session == "run-b"
        assert task.account_owner == ""
        assert sdk.last_options is None

    def test_an_admin_with_no_credential_of_their_own_a_blank_requester_and_an_unregistered_one_run_on_the_instance(
        self,
    ) -> None:
        for requester in ("github:admin", "", "github:nobody-registered"):
            with self.subTest(requester=requester), fake_sdk(success_stream(_ENVELOPE)) as sdk:
                attempt = run_agent(self._task(requester), phase="coding", overlay_skill_metadata={})
                assert attempt.exit_code == 0
                assert sdk.last_options is not None

    def test_an_admin_who_plugged_a_credential_of_their_own_runs_on_it_like_anyone_else(self) -> None:
        self._give("github:admin", "oauth", "admin-own-token")

        with fake_sdk(success_stream(_ENVELOPE)) as sdk:
            attempt = run_agent(self._task("github:admin"), phase="coding", overlay_skill_metadata={})

        assert attempt.exit_code == 0
        assert sdk.last_options is not None
        env = sdk.last_options.env
        assert env["CLAUDE_CODE_OAUTH_TOKEN"] == "admin-own-token"
        assert INSTANCE_SENTINEL not in env.values()

    def test_an_admins_run_keeps_its_personal_pool_when_the_last_login_goes_after_preflight(self) -> None:
        self._give("github:admin", "oauth", "admin-own-token")
        task = self._task("github:admin")

        def remove_the_login(_task: Task, *, lane: str, now: datetime | None = None) -> None:
            self.own_accounts.clear()

        with (
            fake_sdk(success_stream(_ENVELOPE)) as sdk,
            patch("teatree.agents.runner_preparation.maybe_park_for_active_window", remove_the_login),
        ):
            attempt = run_agent(task, phase="coding", overlay_skill_metadata={})

        assert sdk.last_options is None, "the harness opened on the instance pool"
        assert "instance credential is not used" in attempt.error
        assert attempt.account_owner == "github:admin"

    def test_a_personal_run_keeps_its_owner_when_the_requester_identity_is_removed_after_preflight(self) -> None:
        self._give("github:admin", "oauth", "admin-own-token")
        task = self._task("github:admin")

        def unregister(_task: Task, *, lane: str, now: datetime | None = None) -> None:
            OperatorIdentity.objects.filter(user=self.admin).delete()

        with (
            fake_sdk(success_stream(_ENVELOPE)) as sdk,
            patch("teatree.agents.runner_preparation.maybe_park_for_active_window", unregister),
        ):
            attempt = run_agent(task, phase="coding", overlay_skill_metadata={})

        assert sdk.last_options is None
        assert attempt.account_owner == "github:admin"
        assert attempt.error

        with fake_sdk(success_stream(_ENVELOPE)) as retry:
            repeated = run_agent(Task.objects.get(pk=task.pk), phase="coding", overlay_skill_metadata={})

        assert retry.last_options is None
        assert repeated.account_owner == "github:admin"
        assert repeated.error

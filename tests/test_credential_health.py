"""A credential source the provider or the store refuses is set aside, and the next healthy one serves."""

import datetime as dt
import itertools
import os
from contextlib import AbstractContextManager
from dataclasses import replace
from unittest.mock import patch

import pytest
from django.test import TestCase
from django.utils import timezone

from teatree.agents.harness import ClaudeSdkHarness, PydanticAiHarness
from teatree.agents.harness_dispatch import DispatchHarness
from teatree.agents.key_spending import spend_metered_key
from teatree.agents.runner import _resolve_backend_or_failure, _resolve_child_env_or_failure
from teatree.agents.usage_window import LimitSignal, park_or_rotate_on_limit, park_task_on_all_exhausted, pool_held_park
from teatree.config import AgentHarnessProvider
from teatree.config.agent_spawn import AgentConfig, AgentRouteCandidate
from teatree.core.factory.ai_credential_health import ai_credential_signals
from teatree.core.models import AnthropicTokenUsage, ConfigSetting, Session, Task, TaskAttempt, Ticket, UsageWindowState
from teatree.core.models.anthropic_token_usage import HEALTH_TTL, TokenHealthReading
from teatree.credential_config import (
    AllTokensExhaustedError,
    TokenKind,
    resolve_api_key_credential,
    resolve_subscription_credential,
)
from teatree.credential_health import SourceHealth, set_aside_reason
from teatree.credential_inventory import reset_instance_credential_cache
from teatree.credential_recovery import set_account_aside
from teatree.llm.anthropic_limits import LimitCause, LimitMatch
from teatree.llm.rate_limits import MeteredKeySnapshot, RateLimitSnapshot
from teatree.loops.usage_window_recovery import recover_windows
from teatree.utils.secrets import SecretStoreError
from tests.teatree_agents._route_fakes import SECOND_LIKE, register_stub_harnesses, routed_by

KEY_1 = "anthropic/first/api-key"
KEY_2 = "anthropic/second/api-key"
LOGIN_1 = "anthropic/first/oauth-token"
LOGIN_2 = "anthropic/second/oauth-token"
_ISSUES = itertools.count(1)
_REFUSED = LimitMatch(phrase="http 401", cause=LimitCause.PROVIDER_ACCESS_DENIED)


def _reading(*, status_7d: str = "") -> TokenHealthReading:
    return TokenHealthReading(
        organization_id="",
        utilization_5h=None,
        utilization_7d=None,
        status_5h="",
        status_7d=status_7d,
        reset_5h=None,
        reset_7d=None,
    )


def _claimed_task() -> Task:
    ticket = Ticket.objects.create(issue_url=f"https://example.com/i/{next(_ISSUES)}", role=Ticket.Role.AUTHOR)
    task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="coding")
    Task.objects.filter(pk=task.pk).update(status=Task.Status.CLAIMED)
    task.refresh_from_db()
    return task


class CredentialHealthCase(TestCase):
    def setUp(self) -> None:
        self.now = timezone.now()
        self.stored: dict[str, str] = {}
        self.enterContext(patch.dict(os.environ))
        for var in ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "T3_AGENT_HARNESS_PROVIDER", "T3_OVERLAY_NAME"):
            os.environ.pop(var, None)
        for target in (
            "teatree.llm.credentials.read_pass",
            "teatree.credential_config.read_pass",
            "teatree.credential_inventory.read_pass",
        ):
            self.enterContext(patch(target, side_effect=self._read))
        reset_instance_credential_cache()
        self.addCleanup(reset_instance_credential_cache)

    def _read(self, entry: str) -> str:
        value = self.stored.get(entry, f"value-of-{entry}")
        if value == "unreadable":
            raise SecretStoreError(entry)
        return value

    def _route_keys(self, *keys: str, provider: AgentHarnessProvider = AgentHarnessProvider.API_KEY) -> None:
        ConfigSetting.objects.set_value("agent_harness_provider", provider.value)
        ConfigSetting.objects.set_value("anthropic_api_key_pass_paths", list(keys))

    def _refuse(self, key: str, cause: LimitCause = LimitCause.API_CREDIT) -> dt.datetime | None:
        return spend_metered_key(scope="", lane=TaskAttempt.Lane.METERED, signer=key, moment=self.now, cause=cause)

    def _later(self, delta: dt.timedelta) -> AbstractContextManager[object]:
        return patch("django.utils.timezone.now", return_value=self.now + delta)


class TestRefusedMeteredKey(CredentialHealthCase):
    def test_a_refused_first_key_is_not_offered_first_again_after_the_health_ttl(self) -> None:
        self._route_keys(KEY_1, KEY_2)

        assert self._refuse(KEY_1) == self.now

        with self._later(HEALTH_TTL + dt.timedelta(minutes=1)):
            assert resolve_api_key_credential().routed_pass_path == KEY_2

    def test_a_replaced_stored_key_is_offered_again(self) -> None:
        self._route_keys(KEY_1, KEY_2)
        self._refuse(KEY_1)
        self.stored[KEY_1] = "a-new-key"

        recover_windows(self.now + dt.timedelta(minutes=1))

        with self._later(dt.timedelta(minutes=2)):
            assert resolve_api_key_credential().routed_pass_path == KEY_1

    def test_a_key_the_probe_reads_funded_is_offered_again_and_a_depleted_one_is_not(self) -> None:
        self._route_keys(KEY_1, KEY_2)
        self._refuse(KEY_1)
        funded = MeteredKeySnapshot.funded({})

        for hours, snapshot, expected in ((1, MeteredKeySnapshot.depleted({}), KEY_2), (3, funded, KEY_1)):
            with patch("teatree.credential_recovery.read_api_key_status", return_value=snapshot):
                recover_windows(self.now + dt.timedelta(hours=hours))
            with self.subTest(out_of_credits=snapshot.out_of_credits), self._later(dt.timedelta(hours=hours + 1)):
                assert resolve_api_key_credential().routed_pass_path == expected

    def test_a_held_key_is_not_probed_while_a_subscription_login_can_serve(self) -> None:
        self._route_keys(KEY_1, KEY_2)
        ConfigSetting.objects.set_value("anthropic_oauth_pass_paths", [LOGIN_1])
        self._refuse(KEY_1)
        room = TokenHealthReading(
            organization_id="org-room",
            utilization_5h=0.1,
            utilization_7d=0.2,
            status_5h="allowed",
            status_7d="allowed",
            reset_5h=None,
            reset_7d=self.now + dt.timedelta(days=2),
        )

        with (
            patch("teatree.credential_refresh.AccountProber.read", return_value=room),
            patch("teatree.credential_recovery.read_api_key_status") as probe,
        ):
            recover_windows(self.now + dt.timedelta(hours=1))

        probe.assert_not_called()

    def test_a_held_key_is_probed_once_every_login_is_spent(self) -> None:
        self._route_keys(KEY_1, KEY_2)
        ConfigSetting.objects.set_value("anthropic_oauth_pass_paths", [LOGIN_1])
        AnthropicTokenUsage.objects.record(
            LOGIN_1,
            TokenHealthReading(
                organization_id="org-spent",
                utilization_5h=0.1,
                utilization_7d=1.0,
                status_5h="allowed",
                status_7d="rejected",
                reset_5h=None,
                reset_7d=self.now + dt.timedelta(days=2),
            ),
            now=self.now,
        )
        self._refuse(KEY_1)

        with patch(
            "teatree.credential_recovery.read_api_key_status", return_value=MeteredKeySnapshot.funded({})
        ) as probe:
            recover_windows(self.now + dt.timedelta(hours=1))

        probe.assert_called_once()

    def test_a_key_set_aside_while_the_store_was_unreadable_is_not_offered_again_without_a_probe(self) -> None:
        self._route_keys(KEY_1, KEY_2)
        self.stored[KEY_1] = "unreadable"
        self._refuse(KEY_1)
        del self.stored[KEY_1]

        recover_windows(self.now + dt.timedelta(minutes=1))

        with self._later(dt.timedelta(minutes=2)):
            assert resolve_api_key_credential().routed_pass_path == KEY_2


class TestRecheckedLogin(CredentialHealthCase):
    def test_a_held_login_the_probe_reads_healthy_is_probed_once_and_serves(self) -> None:
        ConfigSetting.objects.set_value("anthropic_oauth_pass_paths", [LOGIN_1])
        set_account_aside(LOGIN_1, SourceHealth.INVALID, now=self.now)
        healthy = RateLimitSnapshot.from_headers(
            {
                "anthropic-ratelimit-unified-status": "allowed",
                "anthropic-ratelimit-unified-5h-status": "allowed",
                "anthropic-ratelimit-unified-5h-utilization": "0.1",
                "anthropic-ratelimit-unified-7d-status": "allowed",
                "anthropic-ratelimit-unified-7d-utilization": "0.1",
            }
        )

        with (
            patch("teatree.llm.rate_limits.httpx.post", side_effect=AssertionError("a second probe reader")),
            patch("teatree.credential_config.read_rate_limits", return_value=healthy) as probe,
        ):
            recover_windows(self.now + dt.timedelta(hours=1))
            with self._later(dt.timedelta(hours=1, minutes=1)):
                assert resolve_subscription_credential().routed_pass_path == LOGIN_1

        assert probe.call_count == 1

    def test_a_held_login_the_probe_reads_exhausted_with_no_reset_stays_held(self) -> None:
        ConfigSetting.objects.set_value("anthropic_oauth_pass_paths", [LOGIN_1])
        set_account_aside(LOGIN_1, SourceHealth.INVALID, now=self.now)
        rejected = RateLimitSnapshot.from_headers(
            {
                "anthropic-ratelimit-unified-status": "rejected",
                "anthropic-ratelimit-unified-7d-status": "rejected",
                "anthropic-ratelimit-unified-7d-utilization": "1.0",
            }
        )

        with patch("teatree.credential_config.read_rate_limits", return_value=rejected):
            recover_windows(self.now + dt.timedelta(hours=1))

        row = AnthropicTokenUsage.objects.get(pass_path=LOGIN_1)
        assert set_aside_reason(row) is SourceHealth.INVALID
        assert row.is_fresh(self.now + dt.timedelta(days=1))


class TestStoredReason(CredentialHealthCase):
    def _reason(self, account: str) -> SourceHealth | None:
        return set_aside_reason(AnthropicTokenUsage.objects.get(pass_path=account))

    def test_each_set_aside_source_keeps_why_it_is_out(self) -> None:
        self._route_keys(KEY_1, KEY_2, "anthropic/third/api-key", "anthropic/fourth/api-key")
        self.stored["anthropic/third/api-key"] = ""
        self.stored["anthropic/fourth/api-key"] = "unreadable"
        self._refuse(KEY_1, LimitCause.API_CREDIT)
        self._refuse(KEY_2, LimitCause.PROVIDER_ACCESS_DENIED)

        with pytest.raises(SecretStoreError):
            resolve_api_key_credential()

        assert [self._reason(account) for account in (KEY_1, KEY_2)] == [
            SourceHealth.CREDIT_EXHAUSTED,
            SourceHealth.INVALID,
        ]
        assert self._reason("anthropic/third/api-key") is SourceHealth.INVALID
        assert self._reason("anthropic/fourth/api-key") is SourceHealth.STORE_UNREADABLE

    def test_the_held_pool_signal_names_each_key_with_its_reason(self) -> None:
        self._route_keys(KEY_1, KEY_2)
        self._refuse(KEY_1, LimitCause.API_CREDIT)
        self._refuse(KEY_2, LimitCause.PROVIDER_ACCESS_DENIED)

        (signal,) = ai_credential_signals().signals

        assert f"{KEY_1}: credit_exhausted" in signal.summary
        assert f"{KEY_2}: invalid" in signal.summary


class TestUnusableStoredValue(CredentialHealthCase):
    def test_an_empty_entry_is_set_aside_and_the_next_key_signs(self) -> None:
        self._route_keys(KEY_1, KEY_2)
        self.stored[KEY_1] = ""

        assert resolve_api_key_credential().routed_pass_path == KEY_2
        with self._later(HEALTH_TTL + dt.timedelta(minutes=1)):
            assert resolve_api_key_credential().routed_pass_path == KEY_2

    def test_an_unreadable_entry_falls_through_to_the_next_key(self) -> None:
        self._route_keys(KEY_1, KEY_2)
        self.stored[KEY_1] = "unreadable"

        credential = resolve_api_key_credential()

        assert credential.routed_pass_path == KEY_2
        assert credential.resolve() == f"value-of-{KEY_2}"

    def test_with_the_whole_store_unreadable_the_dispatch_parks_for_the_health_ttl(self) -> None:
        self._route_keys(KEY_1, KEY_2)
        self.stored |= {KEY_1: "unreadable", KEY_2: "unreadable"}
        task = _claimed_task()

        with patch("teatree.agents.runner_preparation.shutil.which", return_value="/usr/bin/claude"):
            attempt = _resolve_child_env_or_failure(task, ClaudeSdkHarness(), AgentHarnessProvider.API_KEY)

        task.refresh_from_db()
        assert isinstance(attempt, TaskAttempt)
        assert task.status == Task.Status.PENDING
        assert self.now < task.not_before <= timezone.now() + HEALTH_TTL

    def test_an_unreadable_entry_is_offered_again_after_the_health_ttl(self) -> None:
        self._route_keys(KEY_1, KEY_2)
        self.stored[KEY_1] = "unreadable"
        resolve_api_key_credential()
        del self.stored[KEY_1]

        with self._later(HEALTH_TTL + dt.timedelta(minutes=1)):
            assert resolve_api_key_credential().routed_pass_path == KEY_1


class TestFullyRefusedPool(CredentialHealthCase):
    def _dispatch(self, task: Task) -> object:
        with patch("teatree.agents.runner_preparation.shutil.which", return_value="/usr/bin/claude"):
            return _resolve_child_env_or_failure(task, ClaudeSdkHarness(), AgentHarnessProvider.API_KEY)

    def test_credit_exhaustion_parks_without_a_fault_and_resumes_when_a_key_is_replaced(self) -> None:
        self._route_keys(KEY_1, KEY_2)
        task = _claimed_task()
        for key in (KEY_1, KEY_2):
            self._refuse(key)

        attempts = [self._dispatch(task), self._dispatch(task)]

        task.refresh_from_db()
        assert all(isinstance(attempt, TaskAttempt) for attempt in attempts)
        assert task.status == Task.Status.PENDING
        assert task.not_before is not None
        assert task.not_before > self.now + dt.timedelta(hours=1)
        assert ai_credential_signals().signals == ()

        self.stored[KEY_2] = "a-new-key"
        recover_windows(self.now + dt.timedelta(minutes=1))

        task.refresh_from_db()
        assert task.not_before is None
        with self._later(dt.timedelta(minutes=2)):
            assert ai_credential_signals().signals == ()

    def test_a_pool_with_one_key_left_raises_no_signal(self) -> None:
        self._route_keys(KEY_1, KEY_2)
        self._refuse(KEY_1)

        assert ai_credential_signals().signals == ()

    def test_a_measured_exhaustion_with_no_reset_is_not_a_held_pool(self) -> None:
        self._route_keys(KEY_1, KEY_2)
        for key in (KEY_1, KEY_2):
            AnthropicTokenUsage.objects.record(key, _reading(status_7d="rejected"), now=self.now)

        assert ai_credential_signals().signals == ()

    def _parked_behind_the_held_pool(self) -> Task:
        self._route_keys(KEY_1, KEY_2)
        task = _claimed_task()
        for key in (KEY_1, KEY_2):
            self._refuse(key)
        self._dispatch(task)
        return task

    def _is_released_by_the_next_recovery_pass(self, task: Task) -> bool:
        recover_windows(self.now + dt.timedelta(minutes=1))
        task.refresh_from_db()
        return task.not_before is None

    def test_a_key_added_to_the_pool_releases_the_parked_task(self) -> None:
        task = self._parked_behind_the_held_pool()

        self._route_keys(KEY_1, KEY_2, "anthropic/third/api-key")

        assert self._is_released_by_the_next_recovery_pass(task)

    def test_a_healthy_reading_recorded_over_a_held_key_releases_the_parked_task(self) -> None:
        task = self._parked_behind_the_held_pool()

        AnthropicTokenUsage.objects.record(KEY_1, _reading(), now=self.now)

        assert self._is_released_by_the_next_recovery_pass(task)

    def test_expiring_every_verdict_releases_the_parked_task(self) -> None:
        task = self._parked_behind_the_held_pool()

        AnthropicTokenUsage.objects.expire_all(self.now)

        assert self._is_released_by_the_next_recovery_pass(task)

    def test_a_held_key_measured_exhausted_with_no_reset_keeps_the_task_parked(self) -> None:
        task = self._parked_behind_the_held_pool()

        AnthropicTokenUsage.objects.record(KEY_1, _reading(status_7d="rejected"), now=self.now)

        assert not self._is_released_by_the_next_recovery_pass(task)

    def test_a_pool_still_fully_held_keeps_its_task_parked(self) -> None:
        task = self._parked_behind_the_held_pool()

        assert not self._is_released_by_the_next_recovery_pass(task)

    def test_a_freed_pool_leaves_a_task_parked_behind_the_other_kind(self) -> None:
        ConfigSetting.objects.set_value("anthropic_oauth_pass_paths", [LOGIN_1])
        set_account_aside(LOGIN_1, SourceHealth.INVALID, now=self.now)
        behind_logins = _claimed_task()
        park_task_on_all_exhausted(behind_logins, resets_at=None, lane=TaskAttempt.Lane.SUBSCRIPTION, now=self.now)
        behind_keys = self._parked_behind_the_held_pool()

        self.stored[KEY_2] = "a-new-key"

        assert self._is_released_by_the_next_recovery_pass(behind_keys)
        behind_logins.refresh_from_db()
        assert behind_logins.not_before is not None


class TestNativeAnthropicLane(CredentialHealthCase):
    def setUp(self) -> None:
        super().setUp()
        ConfigSetting.objects.set_value("agent_harness", "pydantic_ai")
        self._route_keys(KEY_1, KEY_2, provider=AgentHarnessProvider.ANTHROPIC_API)
        self.task = _claimed_task()

    def test_the_dispatch_names_the_pool_key_it_signs_with(self) -> None:
        dispatch = _resolve_backend_or_failure(self.task, phase="coding")

        assert isinstance(dispatch.harness, PydanticAiHarness)
        credential = _resolve_child_env_or_failure(self.task, dispatch.harness, dispatch.provider)
        assert credential.account == KEY_1

    def test_a_refused_key_is_set_aside_and_the_next_dispatch_signs_with_the_second(self) -> None:
        assert self._refuse(KEY_1, LimitCause.PROVIDER_ACCESS_DENIED) == self.now

        with self._later(HEALTH_TTL + dt.timedelta(minutes=1)):
            assert _resolve_backend_or_failure(self.task, phase="coding").harness.routed_account == KEY_2

    def test_with_every_key_refused_the_task_parks_instead_of_failing(self) -> None:
        for key in (KEY_1, KEY_2):
            self._refuse(key)

        attempt = _resolve_backend_or_failure(self.task, phase="coding")

        self.task.refresh_from_db()
        assert isinstance(attempt, TaskAttempt)
        assert self.task.status == Task.Status.PENDING

    def test_with_every_key_refused_a_later_route_candidate_serves(self) -> None:
        register_stub_harnesses(self, SECOND_LIKE)
        route = (
            AgentRouteCandidate("pydantic_ai", "claude-opus-5-5", provider="anthropic_api"),
            AgentRouteCandidate(SECOND_LIKE, "second-model"),
        )
        for key in (KEY_1, KEY_2):
            self._refuse(key)

        with routed_by(AgentConfig(skill_models={"code": route})):
            dispatch = _resolve_backend_or_failure(self.task, phase="coding", skills=["code"])

        assert isinstance(dispatch, DispatchHarness)
        assert dispatch.name == SECOND_LIKE

    def test_with_every_key_refused_and_no_later_candidate_the_route_can_use_the_task_parks(self) -> None:
        native = AgentRouteCandidate("pydantic_ai", "claude-opus-5-5", provider="anthropic_api")
        for key in (KEY_1, KEY_2):
            self._refuse(key)

        with routed_by(AgentConfig(skill_models={"code": (native, replace(native, effort="max"))})):
            attempt = _resolve_backend_or_failure(self.task, phase="coding", skills=["code"])

        self.task.refresh_from_db()
        assert isinstance(attempt, TaskAttempt)
        assert attempt.error == pool_held_park(TokenKind.API_KEY)
        assert self.task.status == Task.Status.PENDING

    def test_with_every_key_refused_the_parked_conversation_is_left_in_place(self) -> None:
        for key in (KEY_1, KEY_2):
            self._refuse(key)

        with patch("teatree.agents.harness.rehydrate_thread_for_resume") as rehydrate:
            _resolve_backend_or_failure(self.task, phase="coding")

        rehydrate.assert_not_called()


class TestRefusedLogin(CredentialHealthCase):
    def setUp(self) -> None:
        super().setUp()
        ConfigSetting.objects.set_value("anthropic_oauth_pass_paths", [LOGIN_1, LOGIN_2])
        self.enterContext(patch("teatree.credential_config.refresh_oauth_readings"))
        self.task = _claimed_task()

    def _refuse_login(self, login: str) -> TaskAttempt | None:
        return park_or_rotate_on_limit(
            self.task, _REFUSED, lane=TaskAttempt.Lane.SUBSCRIPTION, now=self.now, signal=LimitSignal(account=login)
        )

    def test_a_refused_login_is_set_aside_and_the_next_login_serves_at_once(self) -> None:
        assert self._refuse_login(LOGIN_1) is not None

        self.task.refresh_from_db()
        assert self.task.not_before == self.now
        assert not UsageWindowState.objects.exists()
        with self._later(dt.timedelta(hours=2)):
            assert resolve_subscription_credential().routed_pass_path == LOGIN_2

    def test_with_every_login_refused_the_task_parks_and_no_login_is_offered(self) -> None:
        self._refuse_login(LOGIN_1)

        assert self._refuse_login(LOGIN_2) is not None

        self.task.refresh_from_db()
        assert self.task.status == Task.Status.PENDING
        assert self.task.not_before > self.now + dt.timedelta(hours=1)
        with pytest.raises(AllTokensExhaustedError):
            resolve_subscription_credential()

"""Money is spent only once no subscription login can serve, and only on the routes ``agent_route_order`` lists."""

import contextlib
import logging
import os
from collections.abc import AsyncGenerator
from datetime import timedelta
from functools import partial
from unittest.mock import patch

import pytest
from django.test import TestCase
from django.utils import timezone

import teatree.agents.harness_dispatch as harness_dispatch_mod
import teatree.agents.model_tiering as model_tiering_mod
import teatree.agents.runner as runner_mod
from teatree.agents import harness_registry
from teatree.agents.harness_build_context import HarnessBuildContext
from teatree.agents.harness_dispatch import DispatchHarness, resolve_dispatch_harness
from teatree.agents.harness_registry import (
    HarnessCapabilities,
    HarnessFallbackError,
    HarnessFallbackKind,
    HarnessSpec,
    register_harness,
)
from teatree.agents.login_outage_alert import announce_every_login_out
from teatree.agents.runner import run_agent
from teatree.agents.skill_routing import clear_route_availability_cache
from teatree.config import AgentHarness, AgentHarnessProvider, get_effective_settings
from teatree.config.agent_spawn import AgentConfig, AgentRouteCandidate
from teatree.core.modelkit.phases import KNOWN_PHASES
from teatree.core.models import AnthropicTokenUsage, ConfigSetting, Session, Task, TaskAttempt
from teatree.core.repair_loop import IterationStalled
from teatree.credential_health import SourceHealth, set_aside
from teatree.credential_readings import reading_from
from teatree.llm.credentials import CredentialError
from teatree.llm.rate_limits import RateLimitSnapshot
from teatree.paid_gate import UNREAD_GRACE, LoginState, paid_verdict
from teatree.types import SkillMetadata
from tests._credential_readings import oauth_headers
from tests.factories import planned_ticket
from tests.teatree_agents._route_fakes import scripted_session
from tests.teatree_agents._sdk_fake import FakeHarnessSession, assistant_tool_use, result_message

_FIRST, _SECOND = "anthropic/first/oauth", "anthropic/second/oauth"
_SONNET = "claude-sonnet-5-5"
_OPUS = "claude-opus-5-5"
_ROUTES = AgentConfig(
    skill_models={
        "route-skill": (
            AgentRouteCandidate("claude_sdk", _SONNET),
            AgentRouteCandidate("metered_test_backend", _SONNET),
        ),
    }
)


def _failing(kind: HarnessFallbackKind, message: str) -> type[FakeHarnessSession]:
    class _Failing(FakeHarnessSession):
        async def query(self, prompt: str) -> None:
            del prompt
            raise HarnessFallbackError(message, kind=kind)

    return _Failing


class _Crashing(FakeHarnessSession):
    async def query(self, prompt: str) -> None:
        del prompt
        message = "the agent process crashed"
        raise RuntimeError(message)


_EXPIRED_LOGIN = result_message(
    is_error=True, subtype="error_during_execution", result="API Error: 401", api_error_status=401
)


class _Harness:
    def __init__(self, session: type[FakeHarnessSession], capabilities: HarnessCapabilities) -> None:
        self._session = session
        self.capabilities = capabilities

    @contextlib.asynccontextmanager
    async def open(self, options: object) -> AsyncGenerator[FakeHarnessSession]:
        del options
        yield self._session([assistant_tool_use(), result_message()])


class PaidLaneCase(TestCase):
    def setUp(self) -> None:
        clear_route_availability_cache()
        self.addCleanup(clear_route_availability_cache)
        self.enterContext(patch.dict(os.environ, {"ANTHROPIC_API_KEY": "sk-ant-test"}))
        for name in ("CLAUDE_CODE_OAUTH_TOKEN", "T3_OVERLAY_NAME"):
            os.environ.pop(name, None)
        ConfigSetting.objects.set_value("anthropic_oauth_pass_paths", [_FIRST, _SECOND])
        ConfigSetting.objects.set_value("agent_harness_provider", "subscription_oauth")
        self.opened: list[str] = []
        self.metered_gap: str | None = None
        self.register("claude_sdk", FakeHarnessSession)
        self.register("metered_test_backend", FakeHarnessSession, metered=True)
        self.enterContext(patch.object(harness_dispatch_mod, "resolve_agent_config", return_value=_ROUTES))

    def register(
        self,
        name: str,
        session: type[FakeHarnessSession],
        *,
        metered: bool = False,
        refusal: Exception | None = None,
    ) -> None:
        previous = harness_registry._REGISTRY.get(name)
        if previous is None:
            self.addCleanup(harness_registry._REGISTRY.pop, name, None)
        else:
            self.addCleanup(register_harness, previous)
        capabilities = HarnessCapabilities(metered_lane=metered)

        def build(context: HarnessBuildContext) -> _Harness:
            del context
            if refusal is not None:
                raise refusal
            self.opened.append(name)
            return _Harness(session, capabilities)

        register_harness(
            HarnessSpec(
                name=name,
                factory=build,
                capabilities=capabilities,
                allows_provider=not metered,
                unavailable_reason=lambda _context: self.metered_gap if metered else None,
            )
        )

    @staticmethod
    def login(path: str, week: float) -> None:
        status = "rejected" if week >= 1 else "allowed"
        reading = reading_from(RateLimitSnapshot.from_headers(oauth_headers(week, status=status)))
        AnthropicTokenUsage.objects.record(path, reading, now=timezone.now())

    def spend_every_login(self) -> None:
        self.login(_FIRST, 1.0)
        self.login(_SECOND, 1.0)

    @staticmethod
    def task(phase: str = "debugging") -> Task:
        ticket = planned_ticket()
        return Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase=phase)

    def dispatch(
        self, phase: str = "debugging", skill: str = "route-skill", task: Task | None = None
    ) -> DispatchHarness:
        return resolve_dispatch_harness(task or self.task(phase), phase=phase, skills=[skill])

    def run_task(self, task: Task, *, skills: tuple[str, ...] = ("route-skill",)) -> TaskAttempt:
        with (
            patch("teatree.agents.runner_skill_staging.resolve_skill_bundle", return_value=list(skills)),
            patch.object(Task, "renew_lease", lambda self, **_kw: None),
        ):
            return run_agent(task, phase="debugging", overlay_skill_metadata=SkillMetadata())

    @staticmethod
    def metered_attempts(task: Task) -> list[str]:
        return list(task.attempts.filter(lane=TaskAttempt.Lane.METERED).values_list("selected_harness", flat=True))


class TestThePaidOrder(PaidLaneCase):
    def test_a_stall_names_the_paid_order_selected_for_the_next_dispatch(self) -> None:
        self.spend_every_login()
        task = self.task()
        for _ in range(2):
            TaskAttempt.objects.create(
                task=task,
                ended_at=timezone.now(),
                exit_code=1,
                error="build failed",
                selected_harness="first",
                selected_model="earlier",
                skills_loaded=["route-skill"],
            )
        expected = self.dispatch(task=task)
        with pytest.raises(IterationStalled) as stalled:
            task.check_requeue_allowed()
        assert f"Another route: {expected.name} {expected.model}" in stalled.value.halt.notice

    def test_a_stall_names_the_changed_default_the_dispatch_takes_once_the_paid_order_is_refused(self) -> None:
        self.spend_every_login()
        os.environ.pop("ANTHROPIC_API_KEY")
        self.register("changed_default", FakeHarnessSession)
        task = self.task()
        for _ in range(2):
            TaskAttempt.objects.create(
                task=task,
                ended_at=timezone.now(),
                exit_code=1,
                error="build failed",
                selected_harness="claude_sdk",
                selected_model="earlier",
                skills_loaded=["unrouted"],
            )
        ConfigSetting.objects.set_value("agent_harness", "changed_default")

        expected = self.dispatch(skill="unrouted", task=task)

        assert expected.name == "changed_default"
        assert expected.spawn_selection is not None
        with pytest.raises(IterationStalled) as stalled:
            task.check_requeue_allowed()
        assert f"Another route: changed_default {expected.spawn_selection.model}." in stalled.value.halt.notice

    def test_every_login_spent_goes_to_the_api_key_with_the_runs_model(self) -> None:
        self.spend_every_login()

        dispatch = self.dispatch()

        assert (dispatch.name, dispatch.provider, dispatch.model) == (
            "claude_sdk",
            AgentHarnessProvider.API_KEY,
            _SONNET,
        )

    def test_a_measured_spent_login_and_a_refused_login_run_with_the_existing_api_key(self) -> None:
        self.login(_FIRST, 1.0)
        set_aside(_SECOND, SourceHealth.INVALID, now=timezone.now(), value="a-revoked-token")
        task = self.task()

        attempt = self.run_task(task)

        assert (attempt.lane, attempt.exit_code) == (TaskAttempt.Lane.METERED, 0)
        assert self.opened == ["claude_sdk"]
        assert f"{_FIRST}: {LoginState.SPENT.value}" in attempt.fallback_reason
        assert f"{_SECOND}: {LoginState.CANNOT_SERVE.value}" in attempt.fallback_reason

    def test_a_phase_pinned_to_the_plans_harness_and_an_unrouted_one_fall_back_too(self) -> None:
        self.spend_every_login()

        for phase, skill in (("reviewing", "review"), ("planning", "unrouted")):
            assert self.dispatch(phase, skill).provider is AgentHarnessProvider.API_KEY

    def test_every_phase_moves_to_the_api_key_once_every_login_is_spent(self) -> None:
        self.spend_every_login()

        stayed = {
            phase
            for phase in KNOWN_PHASES
            if self.dispatch(phase, "unrouted").provider is not AgentHarnessProvider.API_KEY
        }

        assert stayed == set()

    def test_with_no_usable_api_key_no_paid_route_is_chosen(self) -> None:
        self.spend_every_login()
        os.environ.pop("ANTHROPIC_API_KEY")

        dispatch = self.dispatch()

        assert (dispatch.name, dispatch.provider) == ("claude_sdk", AgentHarnessProvider.SUBSCRIPTION_OAUTH)
        assert "metered_test_backend" not in self.opened

    def test_the_route_order_is_read_on_every_selection(self) -> None:
        self.spend_every_login()
        assert self.dispatch().provider is AgentHarnessProvider.API_KEY

        ConfigSetting.objects.set_value("agent_route_order", ["subscription"])
        assert self.dispatch().provider is AgentHarnessProvider.SUBSCRIPTION_OAUTH

        ConfigSetting.objects.set_value("agent_route_order", ["subscription", "api_key"])
        assert self.dispatch().provider is AgentHarnessProvider.API_KEY

    def test_the_plans_first_composite_takes_the_api_key_before_other_metered_backends(self) -> None:
        ConfigSetting.objects.set_value("agent_harness_provider", "subscription_then_api_key")
        self.spend_every_login()

        assert self.dispatch().provider is AgentHarnessProvider.API_KEY

    def test_one_login_with_room_goes_to_neither(self) -> None:
        self.login(_FIRST, 1.0)
        self.login(_SECOND, 0.2)

        dispatch = self.dispatch()

        assert (dispatch.name, dispatch.provider) == ("claude_sdk", AgentHarnessProvider.SUBSCRIPTION_OAUTH)

    def test_a_refused_or_unread_login_is_not_a_spent_one(self) -> None:
        self.login(_FIRST, 1.0)
        for health in (SourceHealth.STORE_UNREADABLE, SourceHealth.RATE_LIMITED):
            with self.subTest(health=health):
                set_aside(_SECOND, health, now=timezone.now())

                assert self.dispatch().provider is AgentHarnessProvider.SUBSCRIPTION_OAUTH
        AnthropicTokenUsage.objects.filter(pass_path=_SECOND).delete()
        assert self.dispatch().provider is AgentHarnessProvider.SUBSCRIPTION_OAUTH

    def test_a_login_that_cannot_serve_no_longer_keeps_the_paid_order_closed(self) -> None:
        self.login(_FIRST, 1.0)
        set_aside(_SECOND, SourceHealth.INVALID, now=timezone.now(), value="a-revoked-token")

        assert self.dispatch().provider is AgentHarnessProvider.API_KEY

    def test_one_failed_read_keeps_the_paid_order_closed_and_a_quarter_hour_of_failing_stops_holding_it(self) -> None:
        self.login(_FIRST, 1.0)

        AnthropicTokenUsage.objects.mark_unread(_SECOND, now=timezone.now() - timedelta(minutes=1))
        assert self.dispatch().provider is AgentHarnessProvider.SUBSCRIPTION_OAUTH

        went_stale = timezone.now() - UNREAD_GRACE
        AnthropicTokenUsage.objects.filter(pass_path=_SECOND).update(valid_until=went_stale, unread_since=went_stale)
        assert self.dispatch().provider is AgentHarnessProvider.API_KEY

    def test_a_login_listed_twice_with_one_entry_unread_does_not_hold_the_paid_order_closed(self) -> None:
        self.login(_FIRST, 1.0)
        AnthropicTokenUsage.objects.mark_unread(_SECOND, now=timezone.now())
        AnthropicTokenUsage.objects.filter(pass_path__in=[_FIRST, _SECOND]).update(organization_id="org-shared")

        assert self.dispatch().provider is AgentHarnessProvider.API_KEY


class TestAMeteredRouteStaysOffWhileALoginCanServe(PaidLaneCase):
    def test_a_metered_harness_pinned_for_the_installation_rides_the_plans_while_a_login_has_room(self) -> None:
        ConfigSetting.objects.set_value("agent_harness", "metered_test_backend")
        ConfigSetting.objects.filter(key="agent_harness_provider").delete()
        self.login(_FIRST, 0.2)

        dispatch = self.dispatch("planning", "unrouted")

        assert (dispatch.name, dispatch.provider) == ("claude_sdk", AgentHarnessProvider.SUBSCRIPTION_OAUTH)

    def test_a_metered_harness_pinned_for_one_phase_rides_the_plans_while_a_login_has_room(self) -> None:
        self.register("pydantic_ai", FakeHarnessSession, metered=True)
        pinned = AgentConfig(phase_harness={"planning": AgentHarness.PYDANTIC_AI})
        self.enterContext(patch.object(model_tiering_mod, "resolve_agent_config", return_value=pinned))
        self.login(_FIRST, 0.2)

        dispatch = self.dispatch("planning", "unrouted")

        assert (dispatch.name, dispatch.provider) == ("claude_sdk", AgentHarnessProvider.SUBSCRIPTION_OAUTH)
        assert "pydantic_ai" not in self.opened

    def test_a_metered_provider_pin_does_not_slip_through_a_plans_candidate_of_a_route(self) -> None:
        ConfigSetting.objects.set_value("agent_harness_provider", "api_key")
        self.login(_FIRST, 0.2)

        dispatch = self.dispatch()

        assert (dispatch.name, dispatch.provider) == ("claude_sdk", AgentHarnessProvider.SUBSCRIPTION_OAUTH)

    def test_a_metered_first_candidate_of_a_route_waits_for_the_paid_order_while_a_login_has_room(self) -> None:
        routes = AgentConfig(skill_models={"metered-first": (AgentRouteCandidate("metered_test_backend", _SONNET),)})
        self.enterContext(patch.object(harness_dispatch_mod, "resolve_agent_config", return_value=routes))
        self.login(_FIRST, 0.2)

        with pytest.raises(harness_registry.NoAvailableHarnessError) as refused:
            self.dispatch("debugging", "metered-first")

        assert any("paid order" in str(rejection) for rejection in refused.value.rejected)

    def test_with_no_subscription_login_configured_a_metered_pin_and_route_run_as_configured(self) -> None:
        ConfigSetting.objects.set_value("anthropic_oauth_pass_paths", [])
        ConfigSetting.objects.set_value("agent_harness", "metered_test_backend")
        ConfigSetting.objects.filter(key="agent_harness_provider").delete()

        assert self.dispatch("planning", "unrouted").name == "metered_test_backend"

    def test_a_metered_installation_harness_is_no_other_lane_while_a_login_has_room(self) -> None:
        ConfigSetting.objects.set_value("agent_harness", "metered_test_backend")
        self.login(_FIRST, 0.2)

        assert not harness_dispatch_mod.another_lane_can_dispatch(TaskAttempt.Lane.SUBSCRIPTION)

    def test_a_metered_installation_harness_is_another_lane_when_no_subscription_login_is_configured(self) -> None:
        ConfigSetting.objects.set_value("anthropic_oauth_pass_paths", [])
        ConfigSetting.objects.set_value("agent_harness", "metered_test_backend")

        assert harness_dispatch_mod.another_lane_can_dispatch(TaskAttempt.Lane.SUBSCRIPTION)


class TestWithNoSubscriptionLoginConfigured(PaidLaneCase):
    def setUp(self) -> None:
        super().setUp()
        ConfigSetting.objects.set_value("anthropic_oauth_pass_paths", [])
        ConfigSetting.objects.set_value("agent_harness_provider", "api_key")

    def route(self, *candidates: AgentRouteCandidate) -> None:
        routes = AgentConfig(skill_models={"keys": candidates})
        self.enterContext(patch.object(harness_dispatch_mod, "resolve_agent_config", return_value=routes))

    def test_a_plans_only_retry_refuses_a_configured_metered_route_even_without_a_login(self) -> None:
        self.route(AgentRouteCandidate("metered_test_backend", _SONNET))
        task = self.task()
        task.execution_reason = "[plans-only-retry]"

        with pytest.raises(harness_registry.NoAvailableHarnessError) as refused:
            self.dispatch(skill="keys", task=task)

        assert any("paid order" in str(rejection) for rejection in refused.value.rejected)
        assert "metered_test_backend" not in self.opened

    def test_a_later_candidate_of_a_route_runs_as_configured_under_the_pin(self) -> None:
        self.route(AgentRouteCandidate("claude_sdk", _OPUS), AgentRouteCandidate("claude_sdk", _SONNET))

        dispatch = resolve_dispatch_harness(self.task(), phase="debugging", skills=["keys"], held_pools=frozenset({0}))

        assert (dispatch.route_candidate_index, dispatch.provider) == (1, AgentHarnessProvider.API_KEY)

    def test_a_later_phase_candidate_runs_as_configured_under_the_pin(self) -> None:
        context = HarnessBuildContext(settings=get_effective_settings(None), phase="debugging")

        selection = harness_dispatch_mod.candidate_selection(context, ["missing_first", "claude_sdk"])

        assert selection is not None
        assert selection.spec.name == "claude_sdk"

    def test_a_later_route_candidate_is_another_lane_when_the_configured_harness_cannot_open(self) -> None:
        ConfigSetting.objects.set_value("agent_harness", "metered_test_backend")
        self.metered_gap = "the broker is down"
        self.route(AgentRouteCandidate("metered_test_backend", _SONNET), AgentRouteCandidate("claude_sdk", _SONNET))

        assert harness_dispatch_mod.another_lane_can_dispatch(TaskAttempt.Lane.SUBSCRIPTION)

    def test_a_later_candidate_declaring_a_metered_provider_is_still_refused(self) -> None:
        metered = AgentHarnessProvider.API_KEY.value
        self.route(
            AgentRouteCandidate("claude_sdk", _OPUS, metered), AgentRouteCandidate("claude_sdk", _SONNET, metered)
        )

        with pytest.raises(harness_registry.NoAvailableHarnessError) as refused:
            resolve_dispatch_harness(self.task(), phase="debugging", skills=["keys"], held_pools=frozenset({0}))

        assert any("paid order" in str(rejection) for rejection in refused.value.rejected)


class TestFailuresStayOnTheSubscription(PaidLaneCase):
    def test_a_failure_with_room_left_never_moves_to_a_paid_lane(self) -> None:
        failures = {
            "crash": {"session": _Crashing},
            "401": {"session": scripted_session([_EXPIRED_LOGIN])},
            "timeout": {"session": _failing(HarnessFallbackKind.TRANSPORT, "the request timed out")},
            "sandbox refusal": {"session": _failing(HarnessFallbackKind.ACCESS, "the sandbox refused the run")},
            "missing login": {"session": FakeHarnessSession, "refusal": CredentialError("no login is configured")},
        }
        self.login(_FIRST, 0.2)
        self.login(_SECOND, 0.2)
        for name, failure in failures.items():
            with self.subTest(failure=name):
                clear_route_availability_cache()
                self.register("claude_sdk", failure["session"], refusal=failure.get("refusal"))
                task = self.task()

                self.run_task(task)

                assert self.metered_attempts(task) == []
                assert "metered_test_backend" not in self.opened


class TestAPaidRunKeepsGoing(PaidLaneCase):
    def test_an_api_key_access_failure_parks_the_run_and_no_other_paid_route_takes_over(self) -> None:
        self.spend_every_login()
        self.register("claude_sdk", _failing(HarnessFallbackKind.ACCESS, "the API key was refused"))
        task = self.task()

        with patch.object(runner_mod, "notify_user"):
            self.run_task(task)

        task.refresh_from_db()
        assert task.status == Task.Status.PENDING
        assert "metered_test_backend" not in self.opened
        assert self.metered_attempts(task) == []
        assert not task.attempts.filter(error__startswith="admission_held").exists()

    def test_the_admins_are_told_once_per_outage_that_every_login_is_out_and_how_each_stands(self) -> None:
        self.spend_every_login()

        with patch.object(runner_mod, "notify_user") as notify:
            self.run_task(self.task())
            self.run_task(self.task())

        texts = {call.args[0] for call in notify.call_args_list}
        keys = {call.kwargs["idempotency_key"] for call in notify.call_args_list}
        assert len(keys) == 1
        assert next(iter(keys)).startswith("all-logins-out:")
        assert all(f"{login}: {LoginState.SPENT.value}" in text for text in texts for login in (_FIRST, _SECOND))

    def test_the_admins_are_told_where_runs_go_in_each_state_of_the_paid_route(self) -> None:
        self.spend_every_login()
        verdict = paid_verdict()
        said: list[str] = []
        announce = partial(
            announce_every_login_out, verdict, lambda text, **_kw: said.append(text), logging.getLogger()
        )

        announce()
        os.environ.pop("ANTHROPIC_API_KEY")
        announce()
        ConfigSetting.objects.set_value("agent_route_order", ["subscription"])
        announce()

        assert [text.split(". ")[1] for text in said] == [
            "Runs go to the API key",
            "Runs go to nowhere yet: no API key can serve, so runs wait for a login or a key",
            "Runs go to nowhere: the route order lists no paid route, so runs wait for a login",
        ]

    def test_a_failing_admin_notice_does_not_fail_the_paid_run(self) -> None:
        self.spend_every_login()

        with patch.object(runner_mod, "notify_user", side_effect=RuntimeError("slack is down")) as notify:
            attempt = self.run_task(self.task())

        assert (attempt.lane, attempt.exit_code) == (TaskAttempt.Lane.METERED, 0)
        notify.assert_called()

    def test_the_admins_are_told_nothing_while_a_login_has_room(self) -> None:
        self.login(_FIRST, 1.0)
        self.login(_SECOND, 0.2)

        with patch.object(runner_mod, "notify_user") as notify:
            self.run_task(self.task())

        notify.assert_not_called()

    def test_a_paid_run_records_each_logins_state_as_its_reason(self) -> None:
        self.spend_every_login()
        task = self.task()

        attempt = self.run_task(task)

        assert attempt.lane == TaskAttempt.Lane.METERED
        assert attempt.fallback_reason.startswith("paid: ")
        assert all(f"{login}: {LoginState.SPENT.value}" in attempt.fallback_reason for login in (_FIRST, _SECOND))

"""A routed candidate refused for credit or access has spent its key, not the route: rotate, else wait for the plans."""

import asyncio
import contextlib
import datetime as dt
import json
import os
from collections.abc import AsyncIterator, Generator
from typing import Any
from unittest.mock import patch

from claude_agent_sdk.types import RateLimitInfo
from django.test import TestCase
from django.utils import timezone

import teatree.agents.harness as harness_mod
import teatree.agents.runner as runner_mod
from teatree.agents import harness_registry
from teatree.agents.credential_policy import PAID_LANE_ROUTE
from teatree.agents.harness_dispatch import DispatchHarness
from teatree.agents.harness_registry import HarnessCapabilities, HarnessSpec, register_harness
from teatree.agents.runner import run_agent
from teatree.agents.runner_route_recording import RouteFailureRecord, park_after_route_failure
from teatree.agents.runner_stream import HarnessOutcome
from teatree.agents.skill_routing import QUOTA_AUTH_HOLD, clear_route_availability_cache
from teatree.agents.usage_window import pool_held_park
from teatree.config.agent_spawn import AgentConfig, AgentRouteCandidate
from teatree.core.modelkit.task_failure_taxonomy import LEASE_LAPSED_PREFIX, FailureKind
from teatree.core.models import (
    LIMIT_PARKED_PREFIX,
    AgentAccountRouteAvailability,
    AnthropicActivePick,
    AnthropicTokenUsage,
    Session,
    Task,
    TaskAttempt,
)
from teatree.credential_config import TokenKind
from teatree.credential_health import SourceHealth
from teatree.credential_recovery import set_account_aside
from teatree.types import SkillMetadata
from tests.factories import planned_ticket
from tests.teatree_agents._metered_keys import KEY_1, KEY_2, cap_the_plans, route_metered_keys
from tests.teatree_agents._route_fakes import (
    CLAUDE_LIKE,
    CLAUDE_SDK,
    StubHarness,
    register_stub_harnesses,
    route_config,
    route_holds_exist,
    routed_by,
    scripted_session,
    two_healthy_oauth_accounts,
)
from tests.teatree_agents._sdk_fake import (
    FakeHarnessSession,
    assistant_text,
    assistant_tool_use,
    cli_api_error,
    fake_sdk,
    result_message,
    success_stream,
)

_SKILL = "ac-python"
_REFUSAL = result_message(
    subtype="error_during_execution", is_error=True, result="The request failed: you are out of credits."
)
_ACCESS_REFUSAL = result_message(
    subtype="error_during_execution",
    is_error=True,
    result="The key was not accepted.",
    api_error_status=401,
)
_SUCCESS = success_stream({"summary": "done", "files_modified": [{"path": "src/x.py", "action": "modified"}]})
_SESSION_REFUSAL = result_message(
    subtype="error_during_execution", is_error=True, result="You've hit your five-hour limit."
)


def test_route_hold_uses_the_reported_reset() -> None:
    reset = timezone.now() + dt.timedelta(hours=3)
    outcome = HarnessOutcome(
        agent_text="",
        result_message=_SESSION_REFUSAL,
        stuck_reason=None,
        rate_limit_info=RateLimitInfo(status="rejected", rate_limit_type="five_hour", resets_at=int(reset.timestamp())),
    )

    hold = RouteFailureRecord(reason="subscription_session: limit", skills=[], outcome=outcome).hold

    assert hold is not None
    assert dt.timedelta(hours=2, minutes=59) < hold < dt.timedelta(hours=3, minutes=1)


def test_access_denial_ignores_a_key_lifetime_as_its_reset() -> None:
    expiration = timezone.now() + dt.timedelta(days=365)
    outcome = HarnessOutcome(
        agent_text="",
        result_message=result_message(subtype="error_during_execution", is_error=True, api_error_status=403),
        stuck_reason=None,
        rate_limit_info=RateLimitInfo(
            status="rejected", rate_limit_type="five_hour", resets_at=int(expiration.timestamp())
        ),
    )

    assert RouteFailureRecord(reason="http 403", skills=[], outcome=outcome).hold == dt.timedelta(hours=1)


@contextlib.contextmanager
def scripted_sdk(*runs: list[Any]) -> Generator[list[str]]:
    """Each SDK client the harness builds plays the next run (the last one repeats); yields the key each signed with."""
    signed: list[str] = []
    with fake_sdk(runs[0]):

        def make_client(*, options: Any = None, **_: object) -> FakeHarnessSession:
            signed.append(options.env.get("ANTHROPIC_API_KEY", ""))
            return FakeHarnessSession(runs[min(len(signed), len(runs)) - 1])

        with patch.object(harness_mod, "ClaudeSDKClient", make_client):
            yield signed


class TestRoutedMeteredCreditRefusal(TestCase):
    refusal: tuple[object, ...] = (cli_api_error(str(_REFUSAL.result), "billing_error"), _REFUSAL)

    def setUp(self) -> None:
        # Vertex is not configured here, so the paid order starts at the API key.
        harness_registry._load_entry_points()
        self.enterContext(patch.dict(harness_registry._REGISTRY))
        harness_registry._REGISTRY.pop("claude_vertex", None)
        ticket = planned_ticket()
        self.task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="coding")

    def _run(
        self, *runs: list[Any], candidates: tuple[str, ...] = (CLAUDE_SDK,), config: AgentConfig | None = None
    ) -> tuple[TaskAttempt, list[str]]:
        with (
            routed_by(config or route_config(_SKILL, *candidates)),
            patch("teatree.agents.runner_skill_staging.resolve_skill_bundle", return_value=[_SKILL]),
            patch.object(Task, "renew_lease", lambda self, **_kw: None),
            scripted_sdk(*runs) as signed,
        ):
            attempt = run_agent(self.task, phase="coding", overlay_skill_metadata=SkillMetadata())
        self.task.refresh_from_db()
        return attempt, signed

    def test_the_refused_key_rotates_to_the_second_key_with_no_route_hold(self) -> None:
        route_metered_keys(self, [KEY_1, KEY_2])
        cap_the_plans()

        attempt, signed = self._run([*self.refusal], _SUCCESS)

        assert signed == [KEY_1, KEY_2]
        assert AnthropicTokenUsage.objects.get(pass_path=KEY_1).is_exhausted
        assert not route_holds_exist()
        assert attempt.exit_code == 0
        assert list(self.task.attempts.order_by("pk").values_list("account", flat=True)) == [KEY_1, KEY_2]

    def test_every_key_spent_parks_until_the_plan_reset_outside_the_route_hold_cap(self) -> None:
        route_metered_keys(self, [KEY_1, KEY_2])
        reset = cap_the_plans()

        for _ in range(3):
            self._run([*self.refusal])

        errors = list(self.task.attempts.values_list("error", flat=True))
        assert self.task.status == Task.Status.PENDING
        assert self.task.not_before == reset
        assert not [error for error in errors if error.startswith(f"{LIMIT_PARKED_PREFIX}route hold")]
        assert not route_holds_exist()

    def test_an_ambient_key_parks_without_re_dispatching(self) -> None:
        route_metered_keys(self, [])
        self.enterContext(patch.dict(os.environ, {"ANTHROPIC_API_KEY": "ambient-metered-key"}))
        reset = cap_the_plans()

        _, signed = self._run([*self.refusal], _SUCCESS)

        assert signed == ["ambient-metered-key"]
        assert self.task.status == Task.Status.PENDING
        assert self.task.not_before == reset
        assert not AnthropicTokenUsage.objects.exists()
        assert not route_holds_exist()

    def test_a_run_that_made_tool_calls_parks_instead_of_re_dispatching(self) -> None:
        route_metered_keys(self, [KEY_1, KEY_2])
        cap_the_plans()

        _, signed = self._run([assistant_tool_use(), *self.refusal], _SUCCESS)

        assert signed == [KEY_1]
        assert self.task.status == Task.Status.PENDING
        assert self.task.not_before is not None
        assert self.task.not_before <= timezone.now()
        assert AnthropicTokenUsage.objects.get(pass_path=KEY_1).is_exhausted
        assert not route_holds_exist()

    def test_a_spent_key_waits_for_the_plans_rather_than_taking_a_configured_candidate(self) -> None:
        register_stub_harnesses(self, CLAUDE_LIKE, capabilities=HarnessCapabilities(metered_lane=True))
        route_metered_keys(self, [KEY_1])
        reset = cap_the_plans()

        _, signed = self._run([*self.refusal], candidates=(CLAUDE_SDK, CLAUDE_LIKE))

        assert signed == [KEY_1]
        assert (self.task.status, self.task.not_before) == (Task.Status.PENDING, reset)
        assert not self.task.attempts.filter(selected_harness=CLAUDE_LIKE).exists()

    def test_an_ambient_key_with_a_later_candidate_still_parks_without_a_route_hold(self) -> None:
        register_stub_harnesses(self, CLAUDE_LIKE, capabilities=HarnessCapabilities(metered_lane=True))
        route_metered_keys(self, [])
        self.enterContext(patch.dict(os.environ, {"ANTHROPIC_API_KEY": "ambient-metered-key"}))
        reset = cap_the_plans()

        attempt, signed = self._run([*self.refusal], candidates=(CLAUDE_SDK, CLAUDE_LIKE))

        assert signed == ["ambient-metered-key"]
        assert (attempt.selected_harness, attempt.route_candidate_index) == (CLAUDE_SDK, 0)
        assert self.task.status == Task.Status.PENDING
        assert self.task.not_before == reset
        assert not route_holds_exist()

    def test_under_api_key_alone_the_refused_key_is_set_aside_with_no_route_hold(self) -> None:
        route_metered_keys(self, [KEY_1], provider="api_key")

        self._run([*self.refusal])

        assert not route_holds_exist()
        spent = AnthropicTokenUsage.objects.get(pass_path=KEY_1)
        assert spent.is_exhausted
        assert self.task.status == Task.Status.PENDING
        assert self.task.attempts.order_by("pk").last().error == pool_held_park(TokenKind.API_KEY)
        assert self.task.attempts.order_by("pk").first().account == KEY_1

    def test_under_api_key_alone_a_later_candidate_the_route_cannot_use_leaves_the_task_parked(self) -> None:
        route_metered_keys(self, [KEY_1], provider="api_key")
        unusable = AgentRouteCandidate("pydantic_ai", "pydantic_ai-model", effort="max")
        route = (AgentRouteCandidate(CLAUDE_SDK, f"{CLAUDE_SDK}-model"), unusable)

        self._run([*self.refusal], config=AgentConfig(skill_models={_SKILL: route}))

        assert self.task.status == Task.Status.PENDING
        assert self.task.attempts.order_by("pk").last().error == pool_held_park(TokenKind.API_KEY)

    def test_a_candidate_already_found_without_a_credential_is_not_a_later_candidate_again(self) -> None:
        route_metered_keys(self, [KEY_1], provider="api_key")
        set_account_aside(KEY_1, SourceHealth.CREDIT_EXHAUSTED, now=timezone.now())
        route = (
            AgentRouteCandidate("pydantic_ai", "claude-opus-5-5", provider="anthropic_api"),
            AgentRouteCandidate(CLAUDE_SDK, f"{CLAUDE_SDK}-model"),
            AgentRouteCandidate("pydantic_ai", "pydantic_ai-model", effort="max"),
        )

        self._run([_SUCCESS], config=AgentConfig(skill_models={_SKILL: route}))

        assert [attempt.error for attempt in self.task.attempts.order_by("pk")] == [pool_held_park(TokenKind.API_KEY)]
        assert self.task.status == Task.Status.PENDING
        assert not route_holds_exist()


class TestRoutedMeteredAccessRefusal(TestRoutedMeteredCreditRefusal):
    refusal: tuple[object, ...] = (_ACCESS_REFUSAL,)


class TestRoutedSubscriptionLimit(TestCase):
    def test_session_limit_rotates_account_without_holding_the_route(self) -> None:
        first, second = two_healthy_oauth_accounts()
        ticket = planned_ticket()
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="coding")

        with (
            routed_by(route_config(_SKILL, CLAUDE_SDK)),
            patch("teatree.agents.runner_skill_staging.resolve_skill_bundle", return_value=[_SKILL]),
            patch("teatree.llm.credentials.read_pass", side_effect=lambda path: path),
            patch.object(Task, "renew_lease", lambda self, **_kw: None),
            scripted_sdk([cli_api_error(str(_SESSION_REFUSAL.result)), _SESSION_REFUSAL]),
        ):
            attempt = run_agent(task, phase="coding", overlay_skill_metadata=SkillMetadata())

        task.refresh_from_db()
        assert attempt.error.startswith(f"{LIMIT_PARKED_PREFIX}rotating")
        assert task.status == Task.Status.PENDING
        assert task.not_before is not None
        assert task.not_before <= timezone.now()
        assert AnthropicActivePick.objects.pick_for("oauth", "") == second
        assert AnthropicTokenUsage.objects.get(pass_path=first).is_exhausted
        assert not route_holds_exist()
        assert attempt.account == first


_LOGIN_NOT_ALLOWED = result_message(
    subtype="error_during_execution",
    is_error=True,
    result='API Error: 403 {"type":"error","error":{"type":"permission_error","details":'
    '{"error_code":"oauth_org_not_allowed"}}}',
    api_error_status=403,
)


class TestARoutedRunItsLoginsOwnSettingRefused(TestCase):
    """A 403 carrying the login-not-allowed code moves the run to the next login and leaves the pool as it is."""

    def setUp(self) -> None:
        ticket = planned_ticket()
        self.task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="coding")
        self.first, self.second = two_healthy_oauth_accounts()

    def _run(self, *runs: list[Any]) -> tuple[TaskAttempt, list[str]]:
        signed: list[str] = []

        def make_client(*, options: Any = None, **_: object) -> FakeHarnessSession:
            signed.append(options.env.get("CLAUDE_CODE_OAUTH_TOKEN", ""))
            return FakeHarnessSession(runs[min(len(signed), len(runs)) - 1])

        with (
            fake_sdk(runs[0]),
            routed_by(route_config(_SKILL, CLAUDE_SDK)),
            patch("teatree.agents.runner_skill_staging.resolve_skill_bundle", return_value=[_SKILL]),
            patch("teatree.llm.credentials.read_pass", side_effect=lambda path: path),
            patch.object(Task, "renew_lease", lambda self, **_kw: None),
            patch.object(harness_mod, "ClaudeSDKClient", make_client),
        ):
            attempt = run_agent(self.task, phase="coding", overlay_skill_metadata=SkillMetadata())
        self.task.refresh_from_db()
        return attempt, signed

    @staticmethod
    def _pool() -> list[tuple[object, ...]]:
        return list(
            AnthropicTokenUsage.objects.order_by("pass_path").values_list(
                "pass_path", "status_5h", "status_7d", "utilization_5h", "utilization_7d"
            )
        )

    def test_the_run_moves_to_the_next_login_with_no_route_hold_and_no_pool_edit(self) -> None:
        pool = self._pool()

        attempt, signed = self._run([_LOGIN_NOT_ALLOWED], _SUCCESS)

        assert signed == [self.first, self.second]
        assert attempt.exit_code == 0
        refused = self.task.attempts.order_by("pk").first()
        assert refused.account == self.first
        assert refused.failure_kind == FailureKind.CREDENTIAL_EXHAUSTED
        assert "subscription use in the coding harness" in refused.error
        assert "spend limit" not in refused.error
        assert not route_holds_exist()
        assert AnthropicActivePick.objects.pick_for("oauth", "") == self.first
        assert self._pool() == pool

    def test_with_every_login_refused_the_route_is_held_on_the_real_cause(self) -> None:
        pool = self._pool()

        self._run([_LOGIN_NOT_ALLOWED])

        assert self.task.status == Task.Status.PENDING
        assert self.task.not_before is not None
        assert self.task.not_before > timezone.now()
        assert set(self.task.attempts.exclude(account="").values_list("account", flat=True)) == {
            self.first,
            self.second,
        }
        held = AgentAccountRouteAvailability.objects.get()
        assert "subscription use in the coding harness" in held.unavailable_reason
        assert self._pool() == pool


class _HangsAfterItsMessages(FakeHarnessSession):
    def __init__(self, messages: list[Any]) -> None:
        super().__init__(messages)
        self._interrupt_landed = asyncio.Event()

    async def receive_response(self) -> AsyncIterator[Any]:
        async for message in super().receive_response():
            yield message
        await self._interrupt_landed.wait()

    async def interrupt(self) -> None:
        await super().interrupt()
        self._interrupt_landed.set()


class TestARoutedRunThatHitsItsRuntimeCeiling(TestCase):
    def setUp(self) -> None:
        self.enterContext(patch.object(runner_mod, "WATCHDOG_MAX_RUNTIME_SECONDS", 1))
        ticket = planned_ticket()
        self.task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="coding")

    def _run(self, *messages: Any) -> TaskAttempt:
        with (
            routed_by(route_config(_SKILL, CLAUDE_SDK)),
            patch("teatree.agents.runner_skill_staging.resolve_skill_bundle", return_value=[_SKILL]),
            patch.object(Task, "renew_lease", lambda self, **_kw: None),
            fake_sdk(list(messages)),
            patch.object(harness_mod, "ClaudeSDKClient", lambda **_: _HangsAfterItsMessages(list(messages))),
        ):
            attempt = run_agent(self.task, phase="coding", overlay_skill_metadata=SkillMetadata())
        self.task.refresh_from_db()
        return attempt

    def test_an_envelope_written_before_the_ceiling_is_kept(self) -> None:
        envelope = {"summary": "implemented", "files_modified": [{"path": "src/x.py", "action": "modified"}]}

        attempt = self._run(assistant_tool_use(), assistant_text(json.dumps(envelope)))

        assert self.task.status == Task.Status.COMPLETED
        assert attempt.result["summary"] == "implemented"

    def test_a_run_with_no_envelope_fails_as_a_runtime_ceiling(self) -> None:
        attempt = self._run(assistant_tool_use(), assistant_text("still reading the fixtures"))

        assert self.task.status == Task.Status.FAILED
        assert attempt.error.startswith("stuck_loop: ")
        assert attempt.failure_kind == FailureKind.RUNTIME_CEILING


LEASE_BOUND = "lease_bound"
SERVER_SESSION = "11111111-2222-4333-8444-555555555555"
_LEASE_REFUSAL = result_message(
    subtype="error_during_execution",
    is_error=True,
    result="Request had invalid authentication credentials.",
    api_error_status=401,
    session_id=SERVER_SESSION,
)


class LeaseBoundHarness(StubHarness):
    """A metered CLI-child route whose credential is a lease that can end before the run does."""

    def __init__(self, *, lapsed: bool) -> None:
        super().__init__(
            HarnessCapabilities(metered_lane=True), scripted_session([assistant_tool_use(), _LEASE_REFUSAL])
        )
        self.lapsed = lapsed

    def lease_lapsed(self) -> bool:
        return self.lapsed


class TestARoutedRunRefusedAfterItsLeaseLapsed(TestCase):
    def setUp(self) -> None:
        clear_route_availability_cache()
        self.addCleanup(clear_route_availability_cache)
        ticket = planned_ticket()
        self.task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="coding")

    def _run(self, *, lapsed: bool) -> TaskAttempt:
        capabilities = HarnessCapabilities(metered_lane=True)
        register_harness(
            HarnessSpec(
                name=LEASE_BOUND,
                factory=lambda _context: LeaseBoundHarness(lapsed=lapsed),
                capabilities=capabilities,
                allows_provider=False,
            )
        )
        self.addCleanup(harness_registry._REGISTRY.pop, LEASE_BOUND, None)
        with (
            routed_by(route_config(_SKILL, LEASE_BOUND)),
            patch("teatree.agents.runner_skill_staging.resolve_skill_bundle", return_value=[_SKILL]),
            patch.object(Task, "renew_lease", lambda self, **_kw: None),
            fake_sdk([]),
        ):
            attempt = run_agent(self.task, phase="coding", overlay_skill_metadata=SkillMetadata())
        self.task.refresh_from_db()
        return attempt

    def test_the_task_is_requeued_at_once_to_resume_with_no_route_hold_and_the_cause_recorded(self) -> None:
        attempt = self._run(lapsed=True)

        assert attempt.error.startswith(LEASE_LAPSED_PREFIX)
        assert self.task.status == Task.Status.PENDING
        assert self.task.not_before is not None
        assert self.task.not_before <= timezone.now()
        assert self.task.session_continuation == Task.SessionContinuation.SELF
        assert not route_holds_exist()
        assert not AnthropicTokenUsage.objects.exists()

    def test_the_same_refusal_on_a_live_lease_still_holds_the_route_for_the_hour(self) -> None:
        attempt = self._run(lapsed=False)

        assert attempt.error.startswith("provider_access_denied:")
        assert self.task.status == Task.Status.PENDING
        assert self.task.not_before is not None
        assert self.task.not_before > timezone.now() + QUOTA_AUTH_HOLD - dt.timedelta(minutes=1)
        assert AgentAccountRouteAvailability.objects.filter(harness=LEASE_BOUND).exists()


class TestAPaidOrderRunRefusedAfterItsLeaseLapsed(TestCase):
    def setUp(self) -> None:
        clear_route_availability_cache()
        self.addCleanup(clear_route_availability_cache)
        ticket = planned_ticket()
        self.task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="coding")

    def _park(self, *, lapsed: bool) -> None:
        dispatch = DispatchHarness(
            harness=LeaseBoundHarness(lapsed=lapsed),
            name=LEASE_BOUND,
            provider=None,
            route_source_skill=PAID_LANE_ROUTE,
            route_candidate_index=0,
            has_later_candidate=True,
        )
        outcome = HarnessOutcome(agent_text="", result_message=_LEASE_REFUSAL, stuck_reason=None)
        record = RouteFailureRecord(reason="http 401", skills=[], outcome=outcome, lease_lapsed=lapsed)
        with patch("teatree.agents.runner_route_recording.park_until") as parked:
            park_after_route_failure(self.task, dispatch, record, phase="coding")
        assert parked.call_args.args[1] <= timezone.now()

    def test_a_lapsed_lease_is_not_a_reason_to_move_on_to_the_next_lane(self) -> None:
        self._park(lapsed=True)

        assert not route_holds_exist()

    def test_the_same_refusal_on_a_live_lease_holds_the_lane_so_the_next_one_takes_over(self) -> None:
        self._park(lapsed=False)

        assert AgentAccountRouteAvailability.objects.filter(harness=LEASE_BOUND).exists()

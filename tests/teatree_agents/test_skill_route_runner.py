"""End-to-end dispatch proofs for ordered per-skill harness routes."""

import contextlib
import tempfile
from collections.abc import AsyncGenerator
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from claude_agent_sdk import ProcessError
from django.test import TestCase
from django.utils import timezone

import teatree.agents.harness_dispatch as harness_dispatch_mod
import teatree.agents.runner as runner_mod
from teatree.agents import harness_registry, runner_preparation
from teatree.agents.harness_build_context import HarnessBuildContext
from teatree.agents.harness_dispatch import resolve_dispatch_harness
from teatree.agents.harness_registry import (
    HarnessCapabilities,
    HarnessFallbackError,
    HarnessFallbackKind,
    HarnessSpec,
    register_harness,
)
from teatree.agents.runner import run_agent
from teatree.agents.runner_stream import HarnessOutcome
from teatree.agents.session_lineage import resume_session_id
from teatree.agents.skill_routing import clear_route_availability_cache
from teatree.config import AgentHarnessProvider
from teatree.config.agent_spawn import AgentConfig, AgentRouteCandidate
from teatree.core.factory.route_health import route_health_signals
from teatree.core.models import (
    AgentAccountRouteAvailability,
    AgentRouteAvailability,
    DeferredQuestion,
    Session,
    Task,
    TaskAttempt,
    Worktree,
)
from teatree.types import SkillMetadata
from tests.factories import planned_ticket
from tests.teatree_agents._route_fakes import CrashingSession, failing_session, route_holds_exist, scripted_session
from tests.teatree_agents._sdk_fake import FakeHarnessSession, result_message, success_stream
from tests.teatree_core.models._shared import _init_repo_with_branch

_TOKEN = "glpat-" + "Kq3" * 8  # privacy-scan:allow synthetic token


class _CrashQuotingACredential(FakeHarnessSession):
    async def query(self, prompt: str) -> None:
        del prompt
        message = f"push failed for https://bot:{_TOKEN}@forge.example/repo.git with {_TOKEN}"
        raise RuntimeError(message)


class _KilledFromOutside(FakeHarnessSession):
    async def query(self, prompt: str) -> None:
        del prompt
        message = "Command failed with exit code -15"
        raise ProcessError(message, exit_code=-15, stderr="Check stderr")


_THREAD_ID = "22222222-2222-4222-8222-222222222222"


class _TypedFailureSession(FakeHarnessSession):
    async def query(self, prompt: str) -> None:
        del prompt
        message = "provider quota exhausted"
        raise HarnessFallbackError(message, kind=HarnessFallbackKind.QUOTA)


class _PostSideEffectFailureSession(FakeHarnessSession):
    async def query(self, prompt: str) -> None:
        del prompt
        message = "transport disconnected after tool execution"
        raise HarnessFallbackError(
            message,
            kind=HarnessFallbackKind.TRANSPORT,
            side_effects_started=True,
            agent_session_id=_THREAD_ID,
        )


class _Harness:
    def __init__(self, session: type[FakeHarnessSession], capabilities: HarnessCapabilities) -> None:
        self._session = session
        self.capabilities = capabilities

    @contextlib.asynccontextmanager
    async def open(self, options: object) -> AsyncGenerator[FakeHarnessSession]:
        del options
        yield self._session(success_stream({"summary": "fallback done"}))


class TestSkillRouteRuntimeFallback(TestCase):
    def setUp(self) -> None:
        clear_route_availability_cache()
        self.built: list[str] = []

    def tearDown(self) -> None:
        for name in ("second_like", "claude_like"):
            harness_registry._REGISTRY.pop(name, None)
        clear_route_availability_cache()

    def _register(
        self,
        name: str,
        session: type[FakeHarnessSession],
        *,
        spawns_cli_child: bool = False,
        metered_lane: bool = False,
    ) -> None:
        capabilities = HarnessCapabilities(
            spawns_cli_child=spawns_cli_child,
            metered_lane=metered_lane,
        )

        def build(context: HarnessBuildContext) -> _Harness:
            del context
            self.built.append(name)
            return _Harness(session, capabilities)

        register_harness(HarnessSpec(name=name, factory=build, capabilities=capabilities, allows_provider=False))

    @staticmethod
    def _config(*names: str) -> AgentConfig:
        return AgentConfig(
            skill_models={
                "route-skill": tuple(AgentRouteCandidate(name, f"{name}-model") for name in names),
            }
        )

    @staticmethod
    def _task() -> Task:
        ticket = planned_ticket()
        return Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket))

    def _run(
        self,
        config: AgentConfig,
        *,
        skills: list[str] | None = None,
        phase: str = "debugging",
        task: Task | None = None,
    ) -> TaskAttempt:
        task = task or self._task()
        with (
            patch.object(harness_dispatch_mod, "resolve_agent_config", return_value=config),
            patch("teatree.agents.runner_skill_staging.resolve_skill_bundle", return_value=skills or ["route-skill"]),
            patch.object(Task, "renew_lease", lambda self, **_kw: None),
        ):
            return run_agent(task, phase=phase, overlay_skill_metadata=SkillMetadata())

    def test_a_failure_never_moves_to_a_configured_metered_candidate(self) -> None:
        self._register("second_like", _TypedFailureSession)
        self._register("claude_like", FakeHarnessSession, metered_lane=True)
        config = AgentConfig(
            skill_models={
                "code": (
                    AgentRouteCandidate("second_like", "second-model"),
                    AgentRouteCandidate("claude_like", "claude-sonnet-5-5"),
                )
            }
        )

        with patch.object(runner_mod, "notify_user") as notify:
            parked = self._run(config, skills=["code"], phase="coding")

        parked.task.refresh_from_db()
        assert parked.task.status == Task.Status.PENDING
        assert parked.task.not_before > timezone.now()
        assert not parked.task.attempts.filter(lane=TaskAttempt.Lane.METERED).exists()
        assert "paid order" in parked.error
        notify.assert_not_called()

    def test_a_metered_first_candidate_with_no_login_configured_runs_without_an_outage_notice(self) -> None:
        self._register("claude_like", FakeHarnessSession, metered_lane=True)

        with patch.object(runner_mod, "notify_user") as notify:
            attempt = self._run(self._config("claude_like"))

        assert attempt.lane == TaskAttempt.Lane.METERED
        notify.assert_not_called()

    def test_typed_runtime_failure_switches_to_the_next_candidate_and_records_provenance(self) -> None:
        self._register("second_like", _TypedFailureSession)
        self._register("claude_like", FakeHarnessSession)

        final = self._run(self._config("second_like", "claude_like"))

        attempts = list(final.task.attempts.order_by("pk"))
        assert self.built == ["second_like", "claude_like"]
        assert len(attempts) == 2
        assert attempts[0].selected_harness == "second_like"
        assert attempts[1].selected_harness == "claude_like"
        assert attempts[1].route_candidate_index == 1
        assert attempts[1].fallback_from_attempt == attempts[0]
        assert attempts[1].fallback_reason == "provider quota exhausted"
        assert final.exit_code == 0

    def test_round_handoff_parks_without_failing_the_route(self) -> None:
        self._register("second_like", FakeHarnessSession)
        self._register("claude_like", FakeHarnessSession)
        terminal = result_message(
            is_error=True,
            subtype="error_during_execution",
            result="The process timed out while discussing authorization and credentials.",
        )
        outcome = HarnessOutcome("work done", terminal, None, tool_calls=1, round_handoff="round ceiling")
        task = self._task()
        task.claim(claimed_by="test-worker", claimed_by_session="session-1")
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory) / "repo"
            _init_repo_with_branch(repo, branch="feature", commits_ahead=1)
            Worktree.objects.create(
                ticket=task.ticket, repo_path=str(repo), branch="feature", extra={"worktree_path": str(repo)}
            )
            with patch.object(runner_mod, "_drive_with_heartbeat", new=AsyncMock(return_value=outcome)):
                parked = self._run(self._config("second_like", "claude_like"), task=task)

        parked.task.refresh_from_db()
        assert self.built == ["second_like"]
        assert parked.error.startswith("limit_parked: round ceiling")
        assert parked.task.status == Task.Status.PENDING
        assert "check the branch and its pipeline" in parked.task.execution_reason
        assert not DeferredQuestion.objects.filter(parked_task=parked.task).exists()
        assert not parked.task.attempts.filter(failure_kind="result_error").exists()
        assert not route_holds_exist()

    def test_agent_crash_narration_does_not_hold_a_route(self) -> None:
        terminal = result_message(
            is_error=True,
            subtype="error_during_execution",
            result="The process timed out while discussing authorization and credentials.",
        )
        self._register("second_like", scripted_session([terminal]))

        attempt = self._run(self._config("second_like"))

        attempt.task.refresh_from_db()
        assert attempt.error.startswith("result_error:")
        assert attempt.task.status == Task.Status.FAILED
        assert attempt.task.not_before is None
        assert not route_holds_exist()

    def test_agent_crash_narration_naming_a_limit_does_not_hold_a_route(self) -> None:
        terminal = result_message(
            is_error=True,
            subtype="error_during_execution",
            result="The run stopped while it changed how the factory reacts to a rate limit and a usage limit.",
        )
        self._register("second_like", scripted_session([terminal]))

        attempt = self._run(self._config("second_like"))

        attempt.task.refresh_from_db()
        assert attempt.task.not_before is None
        assert not AgentRouteAvailability.objects.exists()

    def test_selected_candidate_effort_reaches_spawn_and_attempt_provenance(self) -> None:
        self._register("second_like", FakeHarnessSession)
        config = AgentConfig(
            skill_models={
                "route-skill": (AgentRouteCandidate("second_like", "second-model", effort="medium"),),
            }
        )

        final = self._run(config)

        assert final.reasoning_effort == "medium"

    def test_unsupported_candidate_effort_falls_through_before_dispatch(self) -> None:
        self._register("second_like", FakeHarnessSession)
        self._register("claude_like", FakeHarnessSession)
        config = AgentConfig(
            skill_models={
                "route-skill": (
                    AgentRouteCandidate("second_like", "second-model", effort="max"),
                    AgentRouteCandidate("claude_like", "claude-sonnet-5-5", effort="high"),
                ),
            }
        )

        with patch.dict(
            "teatree.agents.model_tiering.HARNESS_EFFORT_SCALE",
            {"second_like": frozenset({"low", "medium", "high", "xhigh"})},
        ):
            final = self._run(config)

        assert self.built == ["claude_like"]
        assert final.reasoning_effort == "high"
        assert final.route_candidate_index == 1
        assert "effort 'max' is unsupported" in final.fallback_reason

    def test_protocol_failure_does_not_switch_routes(self) -> None:
        self._register("second_like", CrashingSession)
        self._register("claude_like", FakeHarnessSession)

        final = self._run(self._config("second_like", "claude_like"))

        assert self.built == ["second_like"]
        assert (final.failure_kind, final.route_candidate_index) == ("harness_crash", 0)
        assert "response schema" in final.error

    def test_a_route_that_crashes_the_same_way_twice_is_skipped_for_the_hour(self) -> None:
        self._register("second_like", CrashingSession)
        self._register("claude_like", FakeHarnessSession)
        config = self._config("second_like", "claude_like")

        first = self._run(config)
        held_after_one_crash = AgentRouteAvailability.objects.exists()
        self._run(config)
        hold = AgentRouteAvailability.objects.get(harness="second_like")
        self.built.clear()
        final = self._run(config)

        assert first.failure_kind == "harness_crash"
        assert not held_after_one_crash
        assert "crashed twice the same way" in hold.unavailable_reason
        assert timezone.now() + timedelta(minutes=59) <= hold.retry_at <= timezone.now() + timedelta(minutes=61)
        assert self.built == ["claude_like"]
        assert final.selected_harness == "claude_like"

    def test_the_crash_hold_stores_and_shows_no_text_from_the_crash(self) -> None:
        self._register("second_like", _CrashQuotingACredential)
        config = self._config("second_like")

        self._run(config)
        self._run(config)

        hold = AgentRouteAvailability.objects.get(harness="second_like")
        shown = " ".join(signal.summary for signal in route_health_signals().signals)
        assert hold.unavailable_reason.startswith("crashed twice the same way (")
        assert "second_like" in shown
        for text in (_TOKEN, "bot:", "forge.example", "push failed"):
            assert text not in hold.unavailable_reason
            assert text not in shown

    def test_two_runs_killed_from_outside_hold_nothing(self) -> None:
        self._register("second_like", _KilledFromOutside)
        config = self._config("second_like")

        killed = [self._run(config), self._run(config)]

        assert [attempt.failure_kind for attempt in killed] == ["interrupted", "interrupted"]
        assert not AgentRouteAvailability.objects.exists()

    def test_routed_claude_missing_cli_switches_to_the_next_candidate(self) -> None:
        self._register("claude_like", FakeHarnessSession, spawns_cli_child=True)
        self._register("second_like", FakeHarnessSession)

        with patch.object(runner_mod.shutil, "which", return_value=None):
            final = self._run(self._config("claude_like", "second_like"))

        assert self.built == ["claude_like", "second_like"]
        assert final.selected_harness == "second_like"
        assert final.fallback_reason == "claude is not installed"

    def test_routed_claude_credential_gap_switches_to_the_next_candidate(self) -> None:
        self._register("claude_like", FakeHarnessSession, spawns_cli_child=True)
        self._register("second_like", FakeHarnessSession)

        with (
            patch.object(runner_mod.shutil, "which", return_value="/usr/bin/claude"),
            patch.object(
                runner_preparation, "_provider_child_env", side_effect=runner_mod.CredentialError("credential missing")
            ),
        ):
            final = self._run(self._config("claude_like", "second_like"))

        assert self.built == ["claude_like", "second_like"]
        assert final.selected_harness == "second_like"
        assert final.fallback_reason == "credential missing"

    def test_lazy_credential_gap_retains_the_auth_hold(self) -> None:
        self._register("second_like", failing_session(runner_mod.CredentialError("credential missing")))
        self._register("claude_like", FakeHarnessSession)

        final = self._run(self._config("second_like", "claude_like"))

        hold = AgentAccountRouteAvailability.objects.get(harness="second_like")
        assert final.selected_harness == "claude_like"
        assert hold.retry_at >= timezone.now() + timedelta(minutes=59)

    def test_bare_http_429_retains_the_quota_hold(self) -> None:
        failure = result_message(subtype="error_during_execution", is_error=True, api_error_status=429, result="")
        self._register("second_like", scripted_session([failure]))
        self._register("claude_like", FakeHarnessSession)

        final = self._run(self._config("second_like", "claude_like"))

        hold = AgentAccountRouteAvailability.objects.get(harness="second_like")
        assert final.selected_harness == "claude_like"
        assert hold.retry_at >= timezone.now() + timedelta(minutes=59)

    def test_guardrail_block_stays_terminal_on_a_skill_route(self) -> None:
        blocked = result_message(subtype="error_during_execution", is_error=True, result="guardrail_blocked")
        self._register("second_like", scripted_session([blocked]))
        self._register("claude_like", FakeHarnessSession)

        final = self._run(self._config("second_like", "claude_like"))

        final.task.refresh_from_db()
        assert final.task.status == Task.Status.FAILED
        assert final.error.startswith("leak_blocked: ")
        assert self.built == ["second_like"]
        assert not route_holds_exist()

    def test_retryable_failure_after_side_effects_requeues_without_switching(self) -> None:
        self._register("second_like", _PostSideEffectFailureSession)
        self._register("claude_like", FakeHarnessSession)
        config = self._config("second_like", "claude_like")

        attempt = self._run(config)

        attempt.task.refresh_from_db()
        assert self.built == ["second_like"]
        assert attempt.selected_harness == "second_like"
        assert attempt.agent_session_id == _THREAD_ID
        assert attempt.task.status == Task.Status.PENDING
        assert resume_session_id(attempt.task, harness="second_like") == _THREAD_ID
        with patch.object(harness_dispatch_mod, "resolve_agent_config", return_value=config):
            retry = resolve_dispatch_harness(attempt.task, phase="debugging", skills=["route-skill"])
        assert retry.name == "second_like"

    def test_unknown_first_candidate_falls_through_to_installed_second(self) -> None:
        self._register("claude_like", FakeHarnessSession)
        task = self._task()
        config = self._config("second_like", "claude_like")

        with patch.object(harness_dispatch_mod, "resolve_agent_config", return_value=config):
            dispatch = resolve_dispatch_harness(task, phase="debugging", skills=["route-skill"])

        assert dispatch.name == "claude_like"
        assert dispatch.route_candidate_index == 1
        assert str(dispatch.rejected[0]) == "second_like: not registered"

    def test_skill_route_ignores_an_unrelated_invalid_global_harness_provider_pair(self) -> None:
        self._register("second_like", FakeHarnessSession)
        task = self._task()
        config = self._config("second_like")
        unrelated_global = SimpleNamespace(
            agent_harness="pydantic_ai",
            agent_harness_provider=AgentHarnessProvider.SUBSCRIPTION_OAUTH,
        )

        with (
            patch.object(harness_dispatch_mod, "resolve_agent_config", return_value=config),
            patch.object(harness_dispatch_mod, "get_effective_settings", return_value=unrelated_global),
        ):
            dispatch = resolve_dispatch_harness(task, phase="debugging", skills=["route-skill"])

        assert dispatch.name == "second_like"

    def test_invalid_candidate_provider_rejects_that_candidate_and_tries_the_next(self) -> None:
        self._register("second_like", FakeHarnessSession)
        self._register("claude_like", FakeHarnessSession)
        task = self._task()
        config = AgentConfig(
            skill_models={
                "route-skill": (
                    AgentRouteCandidate("second_like", "second-model", provider="not-a-provider"),
                    AgentRouteCandidate("claude_like", "claude-sonnet-5-5"),
                )
            }
        )

        with patch.object(harness_dispatch_mod, "resolve_agent_config", return_value=config):
            dispatch = resolve_dispatch_harness(task, phase="debugging", skills=["route-skill"])

        assert dispatch.name == "claude_like"
        assert dispatch.route_candidate_index == 1
        assert "Invalid agent_harness_provider" in dispatch.rejected[0].reason

    def test_ambiguous_companion_routes_are_recorded_as_one_refusal(self) -> None:
        config = AgentConfig(
            skill_models={
                "code": (AgentRouteCandidate("second_like", "second-model"),),
                "test": (AgentRouteCandidate("claude_like", "claude-opus-5-5"),),
            }
        )

        attempt = self._run(config, skills=["code", "test"])

        assert attempt.exit_code == 1
        assert "multiple loaded skills own an ordered agent route: code, test" in attempt.error
        assert TaskAttempt.objects.filter(task=attempt.task).count() == 1

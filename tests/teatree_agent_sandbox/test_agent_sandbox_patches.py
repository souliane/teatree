"""Under a demanded sandbox no Claude child starts in the worker: each spawn goes through the slot launcher.

Every test drives a vendored public entry point with the real SDK, a stand-in launcher that records how it was started,
and a `claude` on PATH that fails the test if anything starts it.
"""

import ast
import asyncio
import hashlib
import inspect
import json
import os
import shutil
import socket
import tempfile
from collections.abc import AsyncIterator, Callable, Generator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from pkgutil import resolve_name
from typing import cast
from unittest.mock import MagicMock, patch

import pytest
from claude_agent_sdk import ResultMessage
from django.core.exceptions import ImproperlyConfigured
from django.utils import timezone
from django_tasks_db.models import DBTaskResult
from pydantic_ai.messages import ModelMessage
from pydantic_ai.models import Model
from pydantic_ai.models.function import AgentInfo, DeltaToolCall, DeltaToolCalls, FunctionModel

from teatree.agent_sandbox import bridge, dispatch, self_check
from teatree.agent_sandbox.env_scope import scoped_env
from teatree.agents.claude_cli_spawn import APPEND_PROMPT_FILE_FLAG
from teatree.agents.harness import ClaudeSdkHarness
from teatree.agents.one_shot import OneShotSpec, run_one_shot
from teatree.agents.phase_handoff import delivered_phase_handoff
from teatree.agents.runner import _run_agent, run_agent
from teatree.agents.runner_interruption import CeilingSalvage
from teatree.agents.runner_outcomes import record_outcome
from teatree.agents.runner_stream import HarnessOutcome
from teatree.agents.runner_usage import DispatchProvenance
from teatree.agents.usage_window import record_park
from teatree.cli.eval.app_helpers import PROVIDER_ENV_VAR, apply_credential_override
from teatree.cli.eval.metered_routing import IN_CONTAINER_ENV_VAR, should_route_to_docker
from teatree.core.models import LIMIT_PARKED_PREFIX, DeferredQuestion, LoopLease, Session, Task, TaskAttempt, Ticket
from teatree.core.models.known_issue import KnownIssue
from teatree.core.tasks import drain_queue, execute_task
from teatree.deploy_roles import ROLE_SETTING
from teatree.eval.anthropic_api_runner import AnthropicApiRunner
from teatree.eval.api_runner import ApiInProcessRunner, ApiRunnerParams, CleanRoomConfig, build_sdk_options
from teatree.eval.backends import (
    ANTHROPIC_API_BACKEND,
    API_BACKEND,
    FRESH_RUN_BACKENDS,
    PYDANTIC_AI_BACKEND,
    EvalRunner,
    make_runner,
)
from teatree.eval.judge import ClaudeJudge
from teatree.eval.models import EvalRun, EvalSpec, JudgeSpec
from teatree.eval.pydantic_ai_runner import PydanticAiRunner
from teatree.incidents.grant_delivery import GrantDeliveryIncidentDetector
from teatree.llm.credentials import AnthropicApiKeyCredential, AnthropicSubscriptionCredential
from teatree.loop.self_improve.detectors.base import ActionRung
from teatree.loops.dream.replay import ConsolidationExtract, WeightedSnippet
from teatree.loops.dream.sdk_distiller import sdk_distill
from teatree.loops.dream.sdk_eval_synthesizer import sdk_spec_synthesizer
from teatree.loops.worker import WorkerSeams
from teatree.ops.models import RunGrantDelivery
from teatree.task_queues import LOOPS_QUEUE
from tests._agent_sandbox_worker_kit import (
    ENVELOPE,
    Worker,
    held_child_stopped_from_outside,
    install_stack_skills,
    planned_task,
    running_worker,
)
from tests._control_plane import CONTROL_PLANE, measured_places

SYNTHESIZED = {
    "scenario_name": "n",
    "context_preamble": "c",
    "prompt": "p",
    "expect": ["e"],
    "fail_tool_call": {"name": "Bash", "input": {"command": "f"}},
    "pass_tool_call": {"name": "Read", "input": {}},
}
STOP_CARD = {
    "summary": "blocked on access",
    "needs_user_input": True,
    "user_input_kind": "credentials",
    "user_input_checked": ["the repository could not be read"],
    "user_input_reason": "Can the factory be given read access to the repository?",
    "user_input_card": {
        "why": "The run could not read the repository.",
        "blocker": "No read access.",
        "options": [
            {"label": "Grant read access", "description": "Give the factory read access.", "recommended": True},
            {"label": "Leave it", "description": "Leave the ticket as it is.", "recommended": False},
        ],
    },
}


@pytest.fixture
def worker(monkeypatch: pytest.MonkeyPatch) -> Iterator[Worker]:
    with running_worker(monkeypatch) as worker:
        yield worker


@pytest.fixture
def stack_skills_installed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install_stack_skills(tmp_path, monkeypatch)


@pytest.mark.django_db
@pytest.mark.usefixtures("stack_skills_installed")
class TestADispatchedAttempt:
    def test_starts_the_slot_launcher_with_its_grant_the_bridge_command_and_a_prompt_the_slot_can_read(
        self, worker: Worker
    ) -> None:
        attempt = run_agent(planned_task(), phase="coding", overlay_skill_metadata={})

        [launch] = worker.launches
        env = launch["env"]
        assert isinstance(env, dict)
        servers = json.loads(worker.flag(launch, "mcp-config"))["mcpServers"]
        assert attempt.exit_code == 0, attempt.error
        assert env["FACTORY_AGENT_RUN_TOKEN"]
        assert Path(env["FACTORY_AGENT_RUN_CONTEXT"]).name == "run_context.json"
        assert servers["teatree"]["command"] == str(worker.launchers / "mcp-bridge")
        assert servers["teatree"]["env"]["FACTORY_AGENT_RUN_TOKEN"] == env["FACTORY_AGENT_RUN_TOKEN"]
        assert worker.flag(launch, APPEND_PROMPT_FILE_FLAG).startswith(str(worker.root / "runs"))
        assert not worker.claude_started

    def test_leaves_no_grant_and_no_snapshot_behind(self, worker: Worker) -> None:
        run_agent(planned_task(), phase="coding", overlay_skill_metadata={})

        assert not list((worker.root / "bridge" / "grants").glob("*.json"))
        assert not list((worker.root / "runs" / "context").glob("*/*"))


def _grant_rows(task: Task) -> list[RunGrantDelivery]:
    return list(RunGrantDelivery.objects.filter(task=task).order_by("pk"))


def _token_hash(launch: dict[str, object]) -> str:
    return hashlib.sha256(cast("dict[str, str]", launch["env"])["FACTORY_AGENT_RUN_TOKEN"].encode()).hexdigest()


@pytest.mark.django_db
@pytest.mark.usefixtures("stack_skills_installed")
class TestADispatchThatCannotCarryItsGrant:
    def test_a_normal_dispatch_records_its_delivered_grant_against_its_attempt(self, worker: Worker) -> None:
        task = planned_task()

        attempt = run_agent(task, phase="coding", overlay_skill_metadata={})

        [launch] = worker.launches
        [row] = _grant_rows(task)
        assert (row.outcome, row.attempt_id, row.token_hash) == (
            RunGrantDelivery.Outcome.DELIVERED,
            attempt.pk,
            _token_hash(launch),
        )
        assert row.delivered_at is not None

    def test_overlapping_dispatches_attach_their_own_grants_and_login_metadata(self, worker: Worker) -> None:
        task = planned_task()
        task.claim(claimed_by="first")
        attempts: dict[str, TaskAttempt] = {}

        def drive(claimed: Task, **_kwargs: object) -> TaskAttempt:
            owner = claimed.claimed_by
            run = dispatch.RunScope.current()
            assert run is not None
            run.not_handed = (owner,)
            attempt = TaskAttempt.objects.create(task=claimed)
            attempts[owner] = attempt
            if owner == "first":
                current = Task.objects.get(pk=task.pk)
                current.park(not_before=timezone.now())
                current.claim(claimed_by="second")
                run_agent(current, phase="coding", overlay_skill_metadata={})
            return attempt

        with patch("teatree.agents.runner._run_agent", side_effect=drive):
            run_agent(task, phase="coding", overlay_skill_metadata={})

        first, second = _grant_rows(task)
        assert first.token_hash != second.token_hash
        for owner, row in (("first", first), ("second", second)):
            attempt = attempts[owner]
            attempt.refresh_from_db()
            assert row.attempt_id == attempt.pk
            assert attempt.result["logins_not_handed"] == [owner]

    def test_a_dispatch_with_no_run_scope_starts_no_child_and_is_recorded_on_the_parked_attempt(
        self, worker: Worker
    ) -> None:
        task = planned_task()

        attempt = _run_agent(task, phase="coding", overlay_skill_metadata={})

        task.refresh_from_db()
        [row] = _grant_rows(task)
        assert not worker.launches
        assert (task.status, attempt.error.startswith(LIMIT_PARKED_PREFIX)) == (Task.Status.PENDING, True)
        assert (row.outcome, row.attempt_id) == (RunGrantDelivery.Outcome.NOT_DELIVERED, attempt.pk)
        assert "no run scope" in row.reason

    def test_a_grant_that_could_not_be_minted_parks_the_first_dispatch_and_fails_the_second_and_asks_nobody(
        self, worker: Worker
    ) -> None:
        grants = worker.root / "bridge" / "grants"
        grants.parent.mkdir(parents=True)
        grants.write_text("a file where the grants directory belongs", encoding="utf-8")
        task = planned_task()

        first = run_agent(task, phase="coding", overlay_skill_metadata={})

        task.refresh_from_db()
        [row] = _grant_rows(task)
        assert first.error.startswith(LIMIT_PARKED_PREFIX)
        assert (task.status, task.not_before is not None) == (Task.Status.PENDING, True)
        assert (row.outcome, row.attempt_id) == (RunGrantDelivery.Outcome.NOT_DELIVERED, first.pk)
        assert row.reason

        second = run_agent(task, phase="coding", overlay_skill_metadata={})

        task.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert second.error.startswith("bridge_grant_missing:")
        assert [row.outcome for row in _grant_rows(task)] == [RunGrantDelivery.Outcome.NOT_DELIVERED] * 2
        assert not worker.launches
        assert not DeferredQuestion.objects.exists()


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("stack_skills_installed")
class TestABridgeThatIsNotServing:
    def test_a_bridge_that_is_not_serving_defers_the_dispatch_and_the_next_one_starts_with_a_new_grant(
        self, worker: Worker
    ) -> None:
        bridge_dir = worker.root / "bridge"
        bridge_dir.write_text("a file where the bridge directory belongs", encoding="utf-8")
        task = planned_task()

        deferred = run_agent(task, phase="coding", overlay_skill_metadata={})

        task.refresh_from_db()
        assert not worker.launches
        assert (task.status, task.not_before is not None) == (Task.Status.PENDING, True)
        [first] = _grant_rows(task)
        assert (first.outcome, first.attempt_id) == (RunGrantDelivery.Outcome.DEFERRED, deferred.pk)

        bridge_dir.unlink()
        run_agent(task, phase="coding", overlay_skill_metadata={})

        [launch] = worker.launches
        assert [row.outcome for row in _grant_rows(task)] == [
            RunGrantDelivery.Outcome.DEFERRED,
            RunGrantDelivery.Outcome.DELIVERED,
        ]
        assert _grant_rows(task)[1].token_hash == _token_hash(launch)

    def test_a_waiting_dispatch_rechecks_after_one_then_two_then_every_five_minutes_and_never_fails(
        self, worker: Worker
    ) -> None:
        self._break_the_bridge(worker)
        task = planned_task()

        for minutes in (1, 2, 5, 5):
            self._assert_waits(task, minutes=minutes)
        long_ago = timezone.now() - timedelta(days=2)
        RunGrantDelivery.objects.filter(task=task).update(recorded_at=long_ago)
        TaskAttempt.objects.filter(task=task).update(started_at=long_ago, ended_at=long_ago)
        self._assert_waits(task, minutes=5)

        assert not worker.launches
        assert not KnownIssue.objects.filter(kind="access_refused").exists()

    def test_a_delivery_starts_the_pauses_again_at_one_minute(self, worker: Worker) -> None:
        self._break_the_bridge(worker)
        task = planned_task()
        for minutes in (1, 2):
            self._assert_waits(task, minutes=minutes)
        (worker.root / "bridge").unlink()
        run_agent(task, phase="coding", overlay_skill_metadata={})
        assert len(worker.launches) == 1

        bridge.stop_serving()
        shutil.rmtree(worker.root / "bridge")
        self._break_the_bridge(worker)

        self._assert_waits(task, minutes=1)

    def test_a_waiting_task_starts_at_once_when_another_dispatch_gets_its_grant(
        self, worker: Worker, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        measured_places(monkeypatch, 4)
        self._break_the_bridge(worker)
        waiting, held = planned_task(), planned_task(536)
        self._assert_waits(waiting, minutes=1)
        until = timezone.now() + timedelta(hours=1)
        record_park(held, reason=f"{LIMIT_PARKED_PREFIX}the e2e gateway window is held", not_before=until)
        (worker.root / "bridge").unlink()
        other = planned_task(537)
        DBTaskResult.objects.all().delete()

        run_agent(other, phase="coding", overlay_skill_metadata={})

        waiting.refresh_from_db()
        held.refresh_from_db()
        assert (waiting.not_before, held.not_before) == (None, until)
        assert waiting.pk in self._queued_runs()
        assert held.pk not in self._queued_runs()

    def test_a_worker_that_starts_its_bridge_starts_the_waiting_tasks_at_once(self, worker: Worker) -> None:
        self._break_the_bridge(worker)
        task = planned_task()
        self._assert_waits(task, minutes=1)
        (worker.root / "bridge").unlink()
        DBTaskResult.objects.all().delete()

        with patch("teatree.agents.live_orchestrator.start_shared_orchestrator_peer"):
            WorkerSeams().start_live_ingress()

        task.refresh_from_db()
        assert task.not_before is None
        assert self._queued_runs() == [task.pk]

    @staticmethod
    def _break_the_bridge(worker: Worker) -> None:
        (worker.root / "bridge").write_text("a file where the bridge directory belongs", encoding="utf-8")

    @staticmethod
    def _assert_waits(task: Task, *, minutes: int) -> None:
        Task.objects.filter(pk=task.pk).update(admitted_at=timezone.now())
        task.refresh_from_db()
        before = timezone.now()

        run_agent(task, phase="coding", overlay_skill_metadata={})

        task.refresh_from_db()
        assert (task.status, task.admitted_at) == (Task.Status.PENDING, None)
        assert task.not_before is not None
        assert before <= task.not_before - timedelta(minutes=minutes) <= timezone.now()
        walks = DBTaskResult.objects.filter(task_path=drain_queue.module_path, queue_name=LOOPS_QUEUE)
        assert walks.filter(run_after=task.not_before).exists()

    @staticmethod
    def _queued_runs() -> list[int]:
        queued = DBTaskResult.objects.filter(task_path=execute_task.module_path)
        return [row.args_kwargs["args"][0] for row in queued]


@dataclass(frozen=True, slots=True)
class Ending:
    phase: str
    reply: str
    subtype: str = "success"
    is_error: str = ""

    def launcher_environment(self) -> dict[str, str]:
        return {
            "FAKE_LAUNCHER_REPLY": self.reply,
            "FAKE_LAUNCHER_RESULT_SUBTYPE": self.subtype,
            "FAKE_LAUNCHER_IS_ERROR": self.is_error,
        }


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("stack_skills_installed")
class TestARunThatLosesItsGrantWhicheverWayItEnds:
    @pytest.mark.parametrize(
        "ending",
        [
            pytest.param(Ending("coding", json.dumps(ENVELOPE)), id="a-result-envelope-recorded"),
            pytest.param(Ending("coding", json.dumps(STOP_CARD)), id="a-stop-card"),
            pytest.param(Ending("coding", "boom", "error_during_execution", "1"), id="an-error-result"),
            pytest.param(Ending("coding", "stopped at the turn ceiling", "error_max_turns", "1"), id="the-turn-limit"),
            pytest.param(Ending("debugging", "All done, nothing to add."), id="no-result-envelope"),
        ],
    )
    def test_the_first_loss_is_parked_for_a_fresh_grant_and_the_second_fails_the_task_with_a_ticket(
        self, worker: Worker, monkeypatch: pytest.MonkeyPatch, ending: Ending
    ) -> None:
        monkeypatch.setenv("FAKE_LAUNCHER_LOSE_GRANT", "1")
        monkeypatch.setenv("FAKE_LAUNCHER_BRIDGE", "1")
        for name, value in ending.launcher_environment().items():
            monkeypatch.setenv(name, value)
        task = planned_task()
        phase = ending.phase
        Task.objects.filter(pk=task.pk).update(phase=phase)
        task.refresh_from_db()

        first = run_agent(task, phase=phase, overlay_skill_metadata={})

        task.refresh_from_db()
        assert first.error.startswith(LIMIT_PARKED_PREFIX)
        assert (task.status, task.not_before is not None) == (Task.Status.PENDING, True)
        [row] = _grant_rows(task)
        assert (row.outcome, row.attempt_id) == (RunGrantDelivery.Outcome.RAN_WITHOUT_GRANT, first.pk)

        second = run_agent(task, phase=phase, overlay_skill_metadata={})

        task.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert second.error.startswith(RunGrantDelivery.FAILURE_PREFIX)
        assert [row.outcome for row in _grant_rows(task)] == [RunGrantDelivery.Outcome.RAN_WITHOUT_GRANT] * 2
        assert len(worker.launches) == 2
        assert not DeferredQuestion.objects.exists()
        [report] = GrantDeliveryIncidentDetector().detect()
        assert report.requested_rung == ActionRung.TICKET
        assert str(task.pk) in report.summary


@pytest.mark.django_db
class TestTheRecordingWhenTheOverlayRegistryCannotBeRead:
    def test_core_records_the_envelope_as_it_would_without_the_overlay(self) -> None:
        task = planned_task()
        finished = ResultMessage(
            subtype="success",
            duration_ms=1,
            duration_api_ms=1,
            is_error=False,
            num_turns=1,
            session_id="s",
            total_cost_usd=0.0,
            usage={},
            result=json.dumps(ENVELOPE),
        )
        outcome = HarnessOutcome(agent_text=json.dumps(ENVELOPE), result_message=finished, stuck_reason=None)
        salvage = CeilingSalvage(phase="coding", lane="", provenance=DispatchProvenance())

        with patch("teatree.agents.runner_outcomes.get_all_overlays", side_effect=ImproperlyConfigured("no registry")):
            attempt = record_outcome(task, outcome, ClaudeSdkHarness(), salvage)

        assert attempt.pk is not None


@pytest.mark.django_db
@pytest.mark.usefixtures("stack_skills_installed")
class TestARunDispatchedAgainAfterItsChildWasStopped:
    def test_the_second_childs_first_bridge_request_is_served_with_a_new_grant_the_book_looked_up(
        self, worker: Worker, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        task = planned_task()
        monkeypatch.setenv("FAKE_LAUNCHER_HOLD", "1")
        with pytest.raises(Exception, match=r"exit code: -9"), held_child_stopped_from_outside(worker):
            run_agent(task, phase="coding", overlay_skill_metadata={})
        monkeypatch.delenv("FAKE_LAUNCHER_HOLD")
        monkeypatch.setenv("FAKE_LAUNCHER_BRIDGE", "1")

        attempt = run_agent(task, phase="coding", overlay_skill_metadata={})

        stopped, restarted = worker.launches
        rows = _grant_rows(task)
        assert worker.bridge_statuses == [0]
        assert _token_hash(restarted) != _token_hash(stopped)
        assert [row.outcome for row in rows] == [RunGrantDelivery.Outcome.DELIVERED] * 2
        assert (rows[-1].attempt_id, rows[-1].token_hash) == (attempt.pk, _token_hash(restarted))
        assert not list((worker.root / "bridge" / "grants").glob("*.json"))


@pytest.mark.django_db
class TestTheOtherClaudeSpawnsTheWorkerMakes:
    def test_a_one_shot_turn_starts_the_slot_launcher_and_carries_no_grant(self, worker: Worker) -> None:
        answer = run_one_shot("p", OneShotSpec(system_prompt="s", timeout_seconds=60), harness=ClaudeSdkHarness())

        [launch] = worker.launches
        assert answer is not None
        assert json.loads(answer) == ENVELOPE
        assert "FACTORY_AGENT_RUN_TOKEN" not in cast("dict[str, str]", launch["env"])
        assert not worker.claude_started

    def test_the_dream_distiller_starts_the_slot_launcher(
        self, worker: Worker, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("FAKE_LAUNCHER_REPLY", "[]")
        snippet = WeightedSnippet(path=Path("a.md"), kind="memory", weight=1, text="t")

        monkeypatch.setattr("teatree.agents.one_shot.resolve_harness", ClaudeSdkHarness)
        sdk_distill(ConsolidationExtract(snippets=(snippet,)), child_env=dict)

        assert len(worker.launches) == 1
        assert not worker.claude_started

    def test_the_dream_eval_synthesizer_starts_the_slot_launcher(
        self, worker: Worker, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("FAKE_LAUNCHER_REPLY", json.dumps(SYNTHESIZED))

        monkeypatch.setattr("teatree.agents.one_shot.resolve_harness", ClaudeSdkHarness)
        sdk_spec_synthesizer({"scenario_name": "n"}, "slice", child_env=dict)

        assert len(worker.launches) == 1
        assert not worker.claude_started


@pytest.mark.django_db
class TestAPhaseHandoff:
    def test_lives_where_the_slot_reads_and_is_held_inside_the_runs_scope(self, worker: Worker) -> None:
        parent = Task.objects.create(
            ticket=(
                ticket := Ticket.objects.create(overlay="t3-teatree", issue_url="https://example.test/work_items/1")
            ),
            session=Session.objects.create(ticket=ticket),
            phase="planning",
        )
        TaskAttempt.objects.create(task=parent, exit_code=0, result={"summary": "planned"})
        child = Task.objects.create(ticket=ticket, session=parent.session, phase="coding", parent_task=parent)

        with delivered_phase_handoff(child) as handoff:
            assert handoff is not None
            assert handoff.is_relative_to(worker.root / "runs" / "handoff")
            assert dispatch.RunScope.current() is not None

        assert dispatch.RunScope.current() is None


VENDORED = Path(__file__).resolve().parents[2] / "src" / "teatree"
EVAL_HARNESS = "teatree.eval.api_runner.build_sdk_options"
SDK_SPAWN_SITES: dict[str, str] = {
    "agents/harness.py": "teatree.agents.claude_cli_spawn.prepared_spawn.__wrapped__",
    "eval/api_runner.py": EVAL_HARNESS,
    "eval/judge.py": EVAL_HARNESS,
}


def _files_that_start_a_claude_child_through_the_sdk() -> set[str]:
    found: set[str] = set()
    for path in VENDORED.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        query_names = {
            alias.asname or alias.name
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.module == "claude_agent_sdk"
            for alias in node.names
            if alias.name in {"query", "ClaudeSDKClient"}
        }
        called = {
            node.func.id
            for node in ast.walk(tree)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in query_names
        }
        if called:
            found.add(str(path.relative_to(VENDORED)))
    return found


class TestNoClaudeChildCanStartInTheWorkerUnclassified:
    def test_every_file_that_starts_one_through_the_sdk_is_classified(self) -> None:
        assert _files_that_start_a_claude_child_through_the_sdk() == set(SDK_SPAWN_SITES)

    def test_every_classified_site_carries_the_sandbox_hook_in_its_vendored_source(self) -> None:
        sources = {target: inspect.getsource(resolve_name(target)) for target in SDK_SPAWN_SITES.values()}

        assert [target for target, source in sources.items() if "agent_sandbox" not in source] == []


SLOT_OAUTH = "oauth-token-for-the-slot"
METERED_KEY = "metered-key-the-slot-never-gets"


def _eval_spec(tmp_path: Path, **overrides: object) -> EvalSpec:
    agent = tmp_path / "agent.md"
    agent.write_text("# coordinator\n\nread the brief\n", encoding="utf-8")
    fields: dict[str, object] = {
        "name": "coordinator_reads_the_brief",
        "scenario": "the coordinator reads the brief first",
        "agent_path": str(agent),
        "prompt": "What is in the brief?",
        "matchers": (),
        "source_path": tmp_path / "spec.yaml",
        "model": "m",
        "tools": ("Read",),
    } | overrides
    return EvalSpec(**fields)  # type: ignore[arg-type]


@pytest.fixture
def eval_worker(worker: Worker, monkeypatch: pytest.MonkeyPatch) -> Worker:
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", SLOT_OAUTH)
    monkeypatch.setenv("ANTHROPIC_API_KEY", METERED_KEY)
    monkeypatch.setenv("CLAUDE_CODE_USE_VERTEX", "1")
    monkeypatch.setenv("FACTORY_VERTEX_LEASE", "a-lease-for-another-run")
    monkeypatch.delenv(PROVIDER_ENV_VAR, raising=False)
    return worker


def _subscription_runner(**params: object) -> ApiInProcessRunner:
    credential = AnthropicSubscriptionCredential()
    return ApiInProcessRunner(
        ApiRunnerParams(
            conflicting_vars=credential.spec.conflicting_vars,
            forbidden_vars=credential.spec.forbidden_vars,
            throttle_max_attempts=0,
            **params,  # type: ignore[arg-type]
        )
    )


def _shared_scratch(worker: Worker) -> Path:
    return worker.root / "workspace" / "t3-workspaces" / ".t3-eval"


@pytest.mark.django_db
class TestTheEvalHarnessInTheWorker:
    def test_its_model_child_starts_through_the_slot_launcher_with_cwd_prompt_and_home_on_the_shared_volume(
        self, eval_worker: Worker, tmp_path: Path
    ) -> None:
        run = _subscription_runner().run(_eval_spec(tmp_path))

        [launch] = eval_worker.launches
        env = cast("dict[str, str]", launch["env"])
        cwd = Path(env["PWD"])
        assert not eval_worker.claude_started
        assert not run.is_error
        assert cwd.parent == _shared_scratch(eval_worker)
        assert Path(eval_worker.flag(launch, "system-prompt-file")).parent == cwd
        assert {name: scoped_env(env).get(name) for name in ("HOME", "XDG_CONFIG_HOME", "CLAUDE_CONFIG_DIR")} == {
            "HOME": str(cwd),
            "XDG_CONFIG_HOME": str(cwd / ".config"),
            "CLAUDE_CONFIG_DIR": str(cwd / ".claude"),
        }
        assert list(_shared_scratch(eval_worker).iterdir()) == []

    def test_the_request_carries_only_the_subscription_credential_and_no_removed_provider_flags(
        self, eval_worker: Worker, tmp_path: Path
    ) -> None:
        _subscription_runner().run(_eval_spec(tmp_path))

        [launch] = eval_worker.launches
        env = cast("dict[str, str]", launch["env"])
        request = scoped_env(env)
        assert request["CLAUDE_CODE_OAUTH_TOKEN"] == SLOT_OAUTH
        assert not request.get("ANTHROPIC_API_KEY")
        assert "CLAUDE_CODE_USE_VERTEX" not in request
        assert "FACTORY_VERTEX_LEASE" not in request

    def test_a_run_pinned_to_the_metered_key_carries_it_and_not_the_oauth_token(
        self, eval_worker: Worker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(PROVIDER_ENV_VAR, "api_key")
        credential = AnthropicApiKeyCredential()
        runner = ApiInProcessRunner(
            ApiRunnerParams(conflicting_vars=credential.spec.conflicting_vars, throttle_max_attempts=0)
        )

        runner.run(_eval_spec(tmp_path))

        [launch] = eval_worker.launches
        request = scoped_env(cast("dict[str, str]", launch["env"]))
        assert request["ANTHROPIC_API_KEY"] == METERED_KEY
        assert not request.get("CLAUDE_CODE_OAUTH_TOKEN")

    def test_a_seat_is_held_for_the_whole_run(
        self, eval_worker: Worker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen: list[tuple[str, int, bool]] = []
        real_held = dispatch.SlotSeats.held

        @contextmanager
        def watched(owner: str, **terms: float) -> Generator[None]:
            with real_held(owner, **terms):  # type: ignore[arg-type]
                seen.append((owner, len(eval_worker.launches), LoopLease.objects.filter(owner=owner).exists()))
                yield
                seen.append((owner, len(eval_worker.launches), LoopLease.objects.filter(owner=owner).exists()))

        monkeypatch.setattr(dispatch.SlotSeats, "held", staticmethod(watched))

        _subscription_runner().run(_eval_spec(tmp_path))

        [(owner, launches_before, held_before), (_same, launches_after, held_after)] = seen
        assert owner.startswith(f"{dispatch.HOLD_OWNER}eval-")
        assert (launches_before, held_before, launches_after, held_after) == (0, True, 1, True)
        assert not LoopLease.objects.filter(owner=owner).exists()

    @pytest.mark.parametrize(
        ("scenario_cap", "run_cap"),
        [pytest.param(1.5, None, id="the-scenarios-own-cap"), pytest.param(None, 2.0, id="the-runs-cap")],
    )
    def test_a_cap_above_one_dollar_is_refused_before_any_child_starts(
        self, eval_worker: Worker, tmp_path: Path, scenario_cap: float | None, run_cap: float | None
    ) -> None:
        runner = _subscription_runner(**({} if run_cap is None else {"max_budget_usd": run_cap}))

        with pytest.raises(dispatch.SandboxRefusalError, match=r"above the 1(\.0)? USD"):
            runner.run(_eval_spec(tmp_path, max_budget_usd=scenario_cap))

        assert eval_worker.launches == []

    def test_the_metered_key_is_refused_unless_the_run_pins_it(
        self, eval_worker: Worker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN")

        with pytest.raises(dispatch.SandboxRefusalError, match="subscription OAuth token"):
            _subscription_runner().run(_eval_spec(tmp_path))

        assert eval_worker.launches == []

    @pytest.mark.parametrize(
        ("overrides", "reason"),
        [
            pytest.param({"fixture": "git_repo"}, "fixture", id="fixture"),
            pytest.param({"cli_stubs": ("t3",)}, "cli_stubs", id="cli-stubs"),
            pytest.param({"production_hooks": True}, "production_hooks", id="production-hooks"),
            pytest.param({"tools": ("Read", "Agent")}, "sub-agent spawn", id="sub-agent-spawn"),
        ],
    )
    def test_an_unsupported_scenario_is_still_refused_with_its_reason(
        self, eval_worker: Worker, tmp_path: Path, overrides: dict[str, object], reason: str
    ) -> None:
        with pytest.raises(dispatch.SandboxRefusalError, match=reason):
            _subscription_runner().run(_eval_spec(tmp_path, **overrides))

        assert eval_worker.launches == []
        assert not _shared_scratch(eval_worker).exists() or list(_shared_scratch(eval_worker).iterdir()) == []

    def test_the_judge_starts_its_child_through_the_slot_launcher_in_a_held_seat(
        self, eval_worker: Worker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("FAKE_LAUNCHER_REPLY", "PASS")
        spec = _eval_spec(tmp_path, judge=JudgeSpec(rubric="the agent read the brief"))
        owners: list[str] = []
        real_held = dispatch.SlotSeats.held

        @contextmanager
        def watched(owner: str, **terms: float) -> Generator[None]:
            owners.append(owner)
            with real_held(owner, **terms):  # type: ignore[arg-type]
                yield

        monkeypatch.setattr(dispatch.SlotSeats, "held", staticmethod(watched))

        run = EvalRun(
            spec_name=spec.name,
            tool_calls=(),
            text_blocks=("the brief says to read first",),
            terminal_reason="success",
            is_error=False,
            raw_stdout="",
            raw_stderr="",
        )

        ClaudeJudge().grade(spec, run)

        [launch] = eval_worker.launches
        env = cast("dict[str, str]", launch["env"])
        assert not eval_worker.claude_started
        assert Path(env["PWD"]).parent == _shared_scratch(eval_worker)
        assert float(eval_worker.flag(launch, "max-budget-usd")) <= 1.0
        assert [owner.startswith(f"{dispatch.HOLD_OWNER}eval-") for owner in owners] == [True]

    def test_a_host_builds_its_options_as_before(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv(ROLE_SETTING, raising=False)
        config = CleanRoomConfig(
            system_prompt="s",
            workspace=tmp_path,
            cwd=str(tmp_path),
            env={},
            allowed_tools=(),
            model="m",
            max_turns=1,
        )

        assert build_sdk_options(config).cli_path is None


PROBE_VARIABLE = "EVAL_PROBE_PLACEHOLDER"


def _model_that_runs_one_command(calls: list[int], command: str) -> FunctionModel:
    async def answer(_messages: list[ModelMessage], _info: AgentInfo) -> AsyncIterator[str | DeltaToolCalls]:
        await asyncio.sleep(0)
        calls.append(1)
        if len(calls) == 1:
            yield {0: DeltaToolCall(name="Bash", json_args=json.dumps({"command": command}), tool_call_id="c1")}
        else:
            yield "done"

    return FunctionModel(stream_function=answer)


LANES: dict[str, Callable[[Model], EvalRunner]] = {
    API_BACKEND: lambda _model: _subscription_runner(),
    ANTHROPIC_API_BACKEND: lambda model: AnthropicApiRunner(model=model),
    PYDANTIC_AI_BACKEND: lambda model: PydanticAiRunner(model=model),
}


@pytest.mark.django_db
class TestEveryFreshRunLaneInTheWorker:
    @pytest.mark.parametrize("backend", FRESH_RUN_BACKENDS)
    def test_a_scenario_with_cli_stubs_is_refused_before_the_model_or_a_command_runs(
        self, eval_worker: Worker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, backend: str
    ) -> None:
        monkeypatch.setenv(PROBE_VARIABLE, "fake-placeholder-value")
        marker = tmp_path / "the-command-ran"
        calls: list[int] = []
        runner = LANES[backend](_model_that_runs_one_command(calls, f'echo "${PROBE_VARIABLE}" > {marker}'))

        with pytest.raises(dispatch.SandboxRefusalError, match="cli_stubs"):
            runner.run(_eval_spec(tmp_path, tools=("Bash",), cli_stubs=("t3",)))

        assert (calls, marker.exists(), eval_worker.launches) == ([], False, [])

    def test_a_lane_without_a_cli_child_holds_an_eval_seat_while_its_model_answers(
        self, eval_worker: Worker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        held: list[str] = []
        answered_in: list[tuple[str, ...]] = []
        real_held = dispatch.SlotSeats.held

        @contextmanager
        def watched(owner: str, **terms: float) -> Generator[None]:
            with real_held(owner, **terms):  # type: ignore[arg-type]
                held.append(owner)
                yield
                held.remove(owner)

        async def answer(_messages: list[ModelMessage], _info: AgentInfo) -> AsyncIterator[str]:
            await asyncio.sleep(0)
            answered_in.append(tuple(held))
            yield "the brief says to read first"

        monkeypatch.setattr(dispatch.SlotSeats, "held", staticmethod(watched))

        run = AnthropicApiRunner(model=FunctionModel(stream_function=answer)).run(_eval_spec(tmp_path))

        [owners] = answered_in
        assert not run.is_error
        assert [owner.startswith(f"{dispatch.HOLD_OWNER}eval-") for owner in owners] == [True]
        assert (held, eval_worker.launches) == ([], [])

    def test_a_run_on_the_anthropic_api_provider_gives_the_slot_the_metered_key_and_no_oauth_token(
        self, eval_worker: Worker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(PROVIDER_ENV_VAR, "anthropic_api")

        make_runner(API_BACKEND, ApiRunnerParams(throttle_max_attempts=0)).run(_eval_spec(tmp_path))

        [launch] = eval_worker.launches
        request = scoped_env(cast("dict[str, str]", launch["env"]))
        assert request["ANTHROPIC_API_KEY"] == METERED_KEY
        assert not request.get("CLAUDE_CODE_OAUTH_TOKEN")


class TestTheEvalCliInTheWorker:
    @pytest.mark.usefixtures("worker")
    def test_a_metered_run_stays_in_the_worker_instead_of_going_to_docker(self) -> None:
        assert should_route_to_docker(metered=True, local=False) is False

    def test_a_host_still_sends_a_metered_run_to_docker(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv(ROLE_SETTING, raising=False)
        monkeypatch.delenv(IN_CONTAINER_ENV_VAR, raising=False)

        assert should_route_to_docker(metered=True, local=False) is True

    @pytest.mark.parametrize(
        ("credential", "pinned"),
        [pytest.param(None, "subscription_oauth", id="no-flag"), pytest.param("api_key", "api_key", id="explicit")],
    )
    @pytest.mark.usefixtures("worker")
    def test_the_run_rides_the_subscription_unless_the_metered_key_is_named(
        self, monkeypatch: pytest.MonkeyPatch, credential: str | None, pinned: str
    ) -> None:
        monkeypatch.setenv(PROVIDER_ENV_VAR, "api_key")

        apply_credential_override(credential)

        assert os.environ[PROVIDER_ENV_VAR] == pinned


@pytest.mark.django_db
class TestTheWorkersStart:
    @pytest.fixture
    def environment(self, monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, str]]:
        with tempfile.TemporaryDirectory(prefix="wst") as scratch:
            environment = {**CONTROL_PLANE, bridge.BRIDGE_DIR_SETTING: f"{scratch}/bridge"}
            # These checks address the plain scratch bridge, not the deployed image's generation namespace.
            monkeypatch.delenv("FACTORY_GENERATION", raising=False)
            for name, value in environment.items():
                monkeypatch.setenv(name, value)
            yield environment
            bridge.stop_serving()

    @staticmethod
    def _start_the_worker() -> MagicMock:
        with patch("teatree.agents.live_orchestrator.start_shared_orchestrator_peer") as live_ingress:
            WorkerSeams().start_live_ingress()
        return live_ingress

    def test_the_bridge_answers_before_any_dispatch(self, environment: dict[str, str]) -> None:
        assert not self_check._bridge(environment).ok

        self._start_the_worker()

        assert self_check._bridge(environment).ok

    def test_a_socket_file_nobody_listens_on_is_replaced(self, environment: dict[str, str]) -> None:
        stale = Path(environment[bridge.BRIDGE_DIR_SETTING]) / bridge.SOCKET_NAME
        stale.parent.mkdir()
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as leftover:
            leftover.bind(str(stale))
        assert stale.exists()
        assert not bridge.is_serving(stale)

        self._start_the_worker()

        assert self_check._bridge(environment).ok

    def test_nothing_is_served_outside_the_control_plane(
        self, environment: dict[str, str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv(ROLE_SETTING)

        self._start_the_worker()

        assert not (Path(environment[bridge.BRIDGE_DIR_SETTING]) / bridge.SOCKET_NAME).exists()

    def test_a_bridge_that_cannot_bind_leaves_the_worker_running(
        self, environment: dict[str, str], caplog: pytest.LogCaptureFixture
    ) -> None:
        Path(environment[bridge.BRIDGE_DIR_SETTING]).write_text("a file where the directory belongs", encoding="utf-8")

        self._start_the_worker()

        assert "the agent bridge could not start" in caplog.text

    @pytest.mark.usefixtures("environment")
    def test_a_failure_of_any_kind_leaves_the_workers_live_ingress_starting(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        with patch.object(dispatch, "ensure_serving", side_effect=RuntimeError("the sandbox is misconfigured")):
            live_ingress = self._start_the_worker()

        live_ingress.assert_called_once_with()
        assert "the agent bridge could not start (RuntimeError)" in caplog.text

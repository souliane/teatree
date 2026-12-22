"""A run that exhausts its context is recorded under its own kind, retried once from a compacted brief, then halted."""

import json
from collections.abc import Callable
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import ClassVar

from claude_agent_sdk import AssistantMessage, ResultMessage, TextBlock
from django.test import TransactionTestCase

from teatree.agents.harness_build_context import HarnessBuildContext
from teatree.agents.harness_dispatch import _skill_route_selection
from teatree.agents.harness_registry import HarnessCapabilities, HarnessSpec
from teatree.agents.prompt import build_task_prompt
from teatree.agents.runner import run_agent
from teatree.agents.skill_routing import clear_route_availability_cache
from teatree.config.agent_spawn import AgentRouteCandidate
from teatree.core.modelkit.task_failure_taxonomy import HALT_STAMP, FailureKind
from teatree.core.models import Task, TaskAttempt, Ticket, Worktree
from teatree.core.models.repeat_failure import TRIAGE_MARKER
from teatree.incidents.route_fallback import RouteSweep, route_sweep
from teatree.loop.transient_requeue import requeue_transient_failed
from teatree.types import SkillMetadata
from tests._cleanup_proof_kit import run_git
from tests._routed_dispatch_kit import (
    PHASE,
    ROUTE_SKILL,
    SDK_MODEL,
    ScriptedHarness,
    SdkMessage,
    admit_route_fallback_loop,
    finished_run,
    install_skill_root,
    new_planned_task,
    register_fake_harness,
    route_entries,
    text_message,
    use_config_db,
)

CLAUDE = "claude_like_720"
SECOND = "second_like_720"
LONG_ROUTE = (
    AgentRouteCandidate(SECOND, "gpt-6.1-sol"),
    AgentRouteCandidate(CLAUDE, "claude-opus-5-5"),
    AgentRouteCandidate(SECOND, "gpt-6-luna"),
)
OVERFLOW = "prompt is too long: 213456 tokens > 200000 maximum"
FULL_WINDOW = f"result_error: context_exhausted — subtype=error_during_execution — {OVERFLOW}"
OTHER_OVERFLOW = "input length and `max_tokens` exceed context limit"
OTHER_FULL_WINDOW = f"result_error: context_exhausted — subtype=error_during_execution — {OTHER_OVERFLOW}"
BLOCKED_COMPACTION = "result_error: compaction_blocked: the transcript has no room left"
RESUME_REFUSED = (
    "result_error: context_exhausted — subtype=success — the resumed conversation ended without taking a turn"
)
WORK_REFUSED = "landing_unverified: work never landed"
OTHER_WORK_REFUSED = "landing_unverified: HEAD has not advanced past the base"
SERVER_ERROR = "result_error: subtype=error_during_execution — the model API answered 500"
PLAN = "PLAN-MARKER: wire the exhaustion carry-over into the brief builder"
PROGRESS = "PROGRESS-NOTE: models migrated, serializers still to do"
CONTEXT_MARKER = "CONTEXT-MARKER: the ticket's own notes"
COMPACTED_HEADER = "ended with its context window full"
MARGIN_CHARS = 8_000
ENVELOPE_REPLY = json.dumps({"summary": "done"})

type HarnessFactory = Callable[[HarnessBuildContext], ScriptedHarness]


def _bulky_context() -> str:
    return "\n".join([CONTEXT_MARKER, *(f"note {i}: {'x' * 110}" for i in range(400))])


def _refusal(text: str) -> ResultMessage:
    return ResultMessage(
        subtype="error_during_execution",
        duration_ms=10,
        duration_api_ms=8,
        is_error=True,
        num_turns=1,
        session_id="",
        total_cost_usd=None,
        usage=None,
        result=text,
        model_usage=None,
        api_error_status=400,
    )


def _use_route(case: TransactionTestCase, route: tuple[AgentRouteCandidate, ...], build: HarnessFactory) -> None:
    clear_route_availability_cache()
    case.addCleanup(clear_route_availability_cache)
    for name in dict.fromkeys(candidate.harness for candidate in route):
        register_fake_harness(
            case,
            HarnessSpec(
                name=name,
                factory=build,
                capabilities=HarnessCapabilities(),
                allows_provider=False,
                unavailable_reason=lambda _context: None,
            ),
        )
    use_config_db(case, {ROUTE_SKILL: route_entries(route)})
    install_skill_root(case)
    admit_route_fallback_loop()


# TransactionTestCase: run_agent samples usage on a worker thread that a TestCase transaction locks out
class TestAnExhaustedContext(TransactionTestCase):
    databases: ClassVar[set[str]] = {"default"}

    def setUp(self) -> None:
        self.prompts: list[str] = []
        self.script: list[list[SdkMessage]] = []
        _use_route(self, (AgentRouteCandidate(CLAUDE, "claude-opus-5-5"),), self._build)
        self.task = new_planned_task(plan_text=PLAN)
        Ticket.objects.filter(pk=self.task.ticket_id).update(context=_bulky_context())
        self.task.refresh_from_db()

    def _build(self, _context: HarnessBuildContext) -> ScriptedHarness:
        return ScriptedHarness(HarnessCapabilities(), self.script.pop(0), prompts=self.prompts)

    def _run(self, *messages: SdkMessage) -> TaskAttempt:
        self.script.append(list(messages))
        self.task.refresh_from_db()
        attempt = run_agent(self.task, phase=PHASE, overlay_skill_metadata=SkillMetadata())
        self.task.refresh_from_db()
        return attempt

    def _exhausted_run(self) -> TaskAttempt:
        return self._run(text_message(PROGRESS), _refusal(OVERFLOW))

    def _failed_attempt(self, error: str) -> TaskAttempt:
        return TaskAttempt.objects.create(task=self.task, exit_code=1, error=error)

    def test_the_attempt_records_its_own_kind_and_the_size_the_api_refused(self) -> None:
        attempt = self._exhausted_run()

        assert attempt.failure_kind == FailureKind.CONTEXT_EXHAUSTED
        assert attempt.context_tokens == 213_456
        assert self.task.failure_kind == FailureKind.CONTEXT_EXHAUSTED

    def test_a_refusal_that_names_no_size_keeps_the_size_of_the_last_turn(self) -> None:
        turn = AssistantMessage(
            content=[TextBlock(text="reading")],
            model=SDK_MODEL,
            usage={
                "input_tokens": 10,
                "cache_read_input_tokens": 150_000,
                "cache_creation_input_tokens": 5_000,
                "output_tokens": 20,
            },
        )

        attempt = self._run(turn, _refusal("Prompt is too long"))

        assert attempt.failure_kind == FailureKind.CONTEXT_EXHAUSTED
        assert attempt.context_tokens == 155_030

    def test_the_retry_prompt_is_smaller_and_carries_the_plan_the_note_and_the_size(self) -> None:
        self._exhausted_run()
        assert requeue_transient_failed() == 1

        self._run(*finished_run(ENVELOPE_REPLY))

        first, retry = self.prompts
        assert CONTEXT_MARKER in first
        assert len(retry) + MARGIN_CHARS <= len(first)
        assert CONTEXT_MARKER not in retry
        assert PLAN in retry
        assert PROGRESS in retry
        assert "213456 tokens" in retry
        assert "Instructions:" in retry

    def test_the_plan_and_the_note_reach_the_retry_fenced_as_data(self) -> None:
        self._exhausted_run()

        prompt = build_task_prompt(self.task)

        assert "source='previous run plan'" in prompt
        assert "source='previous run progress note'" in prompt

    def test_the_files_the_run_touched_are_read_from_the_worktree(self) -> None:
        with TemporaryDirectory() as tmp:
            repo = Path(tmp)
            run_git(repo, "init", "-q", "-b", "feat-x")
            run_git(repo, "commit", "-q", "--allow-empty", "-m", "init")
            start = run_git(repo, "rev-parse", "HEAD")
            (repo / "new_module.py").write_text("x = 1\n")
            run_git(repo, "add", "new_module.py")
            run_git(repo, "commit", "-q", "-m", "feat: add the module")
            (repo / "scratch.txt").write_text("untracked\n")
            Worktree.objects.create(
                ticket=self.task.ticket, repo_path=str(repo), branch="feat-x", extra={"worktree_path": str(repo)}
            )
            self.task.ticket.merge_extra(merge_into_dicts={"brief_start_heads": {str(self.task.pk): start}})
            self._failed_attempt(FULL_WINDOW)

            prompt = build_task_prompt(self.task)

        assert "new_module.py" in prompt
        assert "scratch.txt" in prompt

    def test_files_that_cannot_be_read_are_said_to_be_unknown_not_listed_as_none(self) -> None:
        self._failed_attempt(FULL_WINDOW)

        assert "Files touched: unknown" in build_task_prompt(self.task)

    def test_a_second_exhaustion_halts_the_task_and_queues_no_third_prompt(self) -> None:
        self._exhausted_run()
        assert requeue_transient_failed() == 1

        self._run(text_message("still reading"), _refusal(OTHER_OVERFLOW))

        assert requeue_transient_failed() == 0
        self.task.refresh_from_db()
        assert self.task.status == Task.Status.FAILED
        assert HALT_STAMP in self.task.execution_reason
        assert self.task.failure_kind == FailureKind.CONTEXT_EXHAUSTED
        assert self.task.attempts.latest("pk").failure_kind == FailureKind.CONTEXT_EXHAUSTED
        assert (
            not Task.objects.filter(ticket=self.task.ticket, status=Task.Status.PENDING)
            .exclude(execution_reason__startswith=TRIAGE_MARKER)
            .exists()
        )
        assert len(self.prompts) == 2

    def test_the_first_exhaustion_is_reopened_whatever_failed_before_it(self) -> None:
        self._failed_attempt(SERVER_ERROR)
        self._failed_attempt(FULL_WINDOW)
        self.task.fail(reason=FULL_WINDOW, by_holder=True)

        assert requeue_transient_failed() == 1
        assert Task.objects.get(pk=self.task.pk).status == Task.Status.PENDING

    def test_an_exhaustion_stored_under_the_old_kind_still_counts(self) -> None:
        self._failed_attempt(FULL_WINDOW)
        TaskAttempt.objects.filter(task=self.task).update(failure_kind=FailureKind.RESULT_ERROR)
        self._failed_attempt(BLOCKED_COMPACTION)
        self.task.fail(reason=BLOCKED_COMPACTION, by_holder=True)

        assert requeue_transient_failed() == 0
        assert HALT_STAMP in Task.objects.get(pk=self.task.pk).execution_reason

    def test_a_run_that_fails_for_another_reason_keeps_its_kind_and_its_full_prompt(self) -> None:
        attempt = self._run(text_message("working"), _refusal("the model API answered 500"))
        assert attempt.failure_kind == FailureKind.RESULT_ERROR
        assert requeue_transient_failed() == 1

        self._run(*finished_run(ENVELOPE_REPLY))

        retry = self.prompts[1]
        assert CONTEXT_MARKER in retry
        assert COMPACTED_HEADER not in retry

    def test_a_refused_resume_keeps_the_full_prompt(self) -> None:
        full = build_task_prompt(self.task)
        self._failed_attempt(RESUME_REFUSED)

        assert build_task_prompt(self.task) == full

    def test_a_park_after_the_exhaustion_does_not_hide_it(self) -> None:
        full = build_task_prompt(self.task)
        self._failed_attempt(FULL_WINDOW)
        self._failed_attempt("limit_parked: checkpoint: worker exiting")

        assert len(build_task_prompt(self.task)) + MARGIN_CHARS <= len(full)


class TestAnExhaustionOnALongerRoute(TransactionTestCase):
    databases: ClassVar[set[str]] = {"default"}

    def setUp(self) -> None:
        _use_route(self, LONG_ROUTE, lambda _context: ScriptedHarness(HarnessCapabilities(), []))
        self.task = new_planned_task()

    def _fail_on(self, candidate: int, error: str) -> TaskAttempt:
        route = LONG_ROUTE[candidate]
        attempt = TaskAttempt.objects.create(
            task=self.task,
            exit_code=1,
            error=error,
            selected_harness=route.harness,
            selected_model=route.model,
            route_candidate_index=candidate,
            route_source_skill=ROUTE_SKILL,
        )
        self.task.fail(reason=error, by_holder=True)
        return attempt

    def test_a_first_exhaustion_is_moved_to_the_next_candidate_by_the_route_sweep(self) -> None:
        attempt = self._fail_on(0, FULL_WINDOW)

        assert route_sweep(self.task, attempt, _skill_route_selection) == RouteSweep(reopen=True)
        assert requeue_transient_failed() == 1
        assert Task.objects.get(pk=self.task.pk).status == Task.Status.PENDING

    def test_a_second_exhaustion_halts_the_task_though_a_candidate_is_untried(self) -> None:
        self._fail_on(0, FULL_WINDOW)
        self._fail_on(1, OTHER_FULL_WINDOW)

        assert requeue_transient_failed() == 0
        halted = Task.objects.get(pk=self.task.pk)
        assert halted.status == Task.Status.FAILED
        assert HALT_STAMP in halted.execution_reason
        assert halted.failure_kind == FailureKind.CONTEXT_EXHAUSTED

    def test_a_second_work_refusal_halts_the_task_though_a_candidate_is_untried(self) -> None:
        self._fail_on(0, WORK_REFUSED)
        self._fail_on(1, OTHER_WORK_REFUSED)

        assert requeue_transient_failed() == 0
        halted = Task.objects.get(pk=self.task.pk)
        assert halted.status == Task.Status.FAILED
        assert HALT_STAMP in halted.execution_reason
        assert halted.failure_kind == FailureKind.LANDING_UNVERIFIED

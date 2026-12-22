"""The driver holds the round ceiling on every runtime and hands the task off at the boundary.

A runtime whose harness takes hooks gets the refusal hook; one that does not (the metered lane)
is interrupted as a round starts past the ceiling, and the run is parked for a bounded continuation.
"""

import asyncio
import contextlib
import shlex
import time
from collections.abc import AsyncGenerator, AsyncIterator
from concurrent.futures import ThreadPoolExecutor
from typing import Any, cast
from unittest.mock import patch

import pytest
from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    SystemMessage,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)
from django.test import TestCase

from teatree.agents import attempt_recorder, round_ceiling, runner_outcomes
from teatree.agents.harness_registry import HarnessCapabilities
from teatree.agents.live_control import LiveFence
from teatree.agents.live_idle import IdlePolicy
from teatree.agents.live_registry import shared_registry
from teatree.agents.round_ceiling import PUSHED_ROUND_CEILING, ROUND_STARTED, ROUND_TOOL_MATCHER, RoundCeiling
from teatree.agents.runner import LoopWatchdog, _build_options, _drive_with_heartbeat
from teatree.agents.runner_heartbeat import HeartbeatRuntime, drive_with_heartbeat
from teatree.agents.runner_outcomes import MAX_ROUND_CONTINUATIONS, outcome_failure
from teatree.agents.runner_route_recording import fallback_reason_for_outcome
from teatree.agents.runner_stream import HarnessOutcome, StreamCapture, drain_turn
from teatree.core.forge_url import is_loop_row_url
from teatree.core.modelkit.phases import COORDINATING_PHASE
from teatree.core.models import DeferredQuestion, Session, Task, Ticket, Worktree
from teatree.loop.slack_answer.orchestration import WorkOrigin, standing_conversation
from teatree.utils.standing_conversation import factory_row_anchor, standing_conversation_anchor
from tests.factories import planned_ticket
from tests.teatree_agents._sdk_fake import (
    FakeHarnessSession,
    InterruptibleSession,
    OneSessionHarness,
    assistant_text,
    result_message,
)

_SESSION = "0f1e2d3c-4b5a-4968-8776-655443322110"
_IDLE_TASK_PK = 9


def _push(tool_id: str) -> list[Any]:
    """A completed push reported through a login-shell wrapper."""
    command = f"/bin/zsh -lc {shlex.quote('git -C /work push origin feature')}"
    use = ToolUseBlock(id=tool_id, name="Bash", input={"command": command, "cwd": ""})
    result = ToolResultBlock(tool_use_id=tool_id, content="", is_error=False)
    return [
        SystemMessage(subtype=ROUND_STARTED, data={"command": command}),
        AssistantMessage(content=[use], model="m"),
        UserMessage(content=[result]),
    ]


class _Harness:
    def __init__(self, messages: list[Any], *, hooks: bool) -> None:
        self.capabilities = HarnessCapabilities(hooks=hooks)
        self._messages = messages
        self.opened_options: Any = None
        self.session: FakeHarnessSession | None = None

    @contextlib.asynccontextmanager
    async def open(self, options: Any) -> AsyncGenerator[FakeHarnessSession]:
        self.opened_options = options
        self.session = FakeHarnessSession(self._messages)
        yield self.session


def _task() -> Task:
    ticket = planned_ticket(role=Ticket.Role.AUTHOR, state=Ticket.State.WORK_STARTED)
    session = Session.objects.create(ticket=ticket, agent_id="agent-1")
    return Task.objects.create(ticket=ticket, session=session, phase="shipping")


def _drive(task: Task, harness: _Harness) -> HarnessOutcome:
    options = _build_options(task, "ctx", phase="shipping", skills=[])
    watchdog = LoopWatchdog(max_runtime_seconds=3600)
    with patch.object(task, "renew_lease", new=lambda **_kw: None):
        return asyncio.run(_drive_with_heartbeat(task, "p", options, harness, watchdog=watchdog))


def _four_rounds() -> list[Any]:
    rounds = [message for n in range(PUSHED_ROUND_CEILING) for message in _push(f"push-{n}")]
    return [*rounds, *_push("push-extra"), assistant_text("still going"), result_message()]


class TestTheDriverHoldsTheCeilingOnEveryRuntime(TestCase):
    def test_a_runtime_without_hooks_is_interrupted_as_the_extra_round_starts(self) -> None:
        harness = _Harness(_four_rounds(), hooks=False)

        outcome = _drive(_task(), harness)

        assert harness.session is not None
        assert harness.session.interrupted
        assert f"{PUSHED_ROUND_CEILING} rounds" in outcome.round_handoff
        assert f"at the start of round {PUSHED_ROUND_CEILING + 1}" in outcome.round_handoff
        assert "still going" not in outcome.agent_text

    def test_a_hook_runtime_gets_the_refusal_hook(self) -> None:
        harness = _Harness(_four_rounds(), hooks=True)

        outcome = _drive(_task(), harness)

        matchers = harness.opened_options.hooks["PreToolUse"]
        assert any(
            m.matcher == ROUND_TOOL_MATCHER and isinstance(getattr(m.hooks[0], "__self__", None), RoundCeiling)
            for m in matchers
        )
        assert harness.session is not None
        assert not harness.session.interrupted
        assert outcome.round_handoff == ""

    def test_a_hook_refusal_is_captured_and_interrupts_the_run(self) -> None:
        ceiling = RoundCeiling(enforce_by_observation=False)
        ceiling.pushes = PUSHED_ROUND_CEILING
        refusal = asyncio.run(
            ceiling.pre_tool_use(
                {
                    "session_id": "test",
                    "transcript_path": "",
                    "cwd": "/work",
                    "hook_event_name": "PreToolUse",
                    "tool_name": "Bash",
                    "tool_input": {"command": "git push origin feature"},
                    "tool_use_id": "push-1",
                },
                None,
                {"signal": None},
            )
        )
        assert cast("dict[str, Any]", refusal)["hookSpecificOutput"]["permissionDecision"] == "deny"
        assert ceiling.handoff

        session = FakeHarnessSession([assistant_text("stopping now"), result_message()])
        outcome = asyncio.run(drain_turn(session, StreamCapture(round_ceiling=ceiling)))
        assert session.interrupted
        assert outcome.round_handoff == ceiling.handoff


class TestTheHandoffParksTheTask(TestCase):
    def test_driver_ended_outcomes_never_become_route_failures(self) -> None:
        terminal = result_message(
            subtype="error_during_execution",
            is_error=True,
            result="The process timed out while discussing authorization and credentials.",
        )
        outcomes = (
            HarnessOutcome("work done", terminal, None, round_handoff="round ceiling"),
            HarnessOutcome("work done", terminal, "deploy", checkpointed=True),
            HarnessOutcome("work done", terminal, "lease reclaimed", lease_lost=True),
            HarnessOutcome("work done", terminal, "operator pause", paused=True),
        )
        task = _task()
        for outcome in outcomes:
            with self.subTest(outcome=outcome):
                assert fallback_reason_for_outcome(outcome, task=task, metered_transport=False) is None
        assert (
            fallback_reason_for_outcome(
                HarnessOutcome("work done", terminal, "watchdog timeout"), task=task, metered_transport=False
            )
            is None
        )

    def test_the_interrupted_run_queues_a_bounded_continuation(self) -> None:
        task = _task()
        task.claim(claimed_by="test-worker", claimed_by_session="session-1")
        outcome = HarnessOutcome(
            agent_text="fixed two tests, pipeline still red on lint",
            result_message=None,
            stuck_reason=None,
            tool_calls=4,
            round_handoff="pushed 3 rounds (ceiling 3 rounds); interrupted at the start of round 4",
        )

        attempt = outcome_failure(task, outcome, phase="shipping")

        task.refresh_from_db()
        assert attempt is not None
        assert attempt.error.startswith("limit_parked: round ceiling")
        assert task.status == Task.Status.PENDING
        assert task.not_before is not None
        assert "check the branch and its pipeline" in task.execution_reason
        assert not DeferredQuestion.objects.filter(parked_task=task).exists()

    def test_fourth_ceiling_stop_fails_instead_of_asking(self) -> None:
        task = _task()
        outcome = HarnessOutcome("still working", None, None, round_handoff="round ceiling")
        for index in range(3):
            task.claim(claimed_by="test-worker", claimed_by_session="session-1")
            attempt = outcome_failure(task, outcome, phase="shipping")
            assert attempt is not None
            assert attempt.error.startswith("limit_parked: round ceiling")
            parks = task.attempts.filter(error__startswith="limit_parked: round ceiling")
            assert sum(1 + repeats for repeats in parks.values_list("park_repeats", flat=True)) == index + 1
            task.refresh_from_db()
            assert task.status == Task.Status.PENDING

        task.claim(claimed_by="test-worker", claimed_by_session="session-1")
        attempt = outcome_failure(task, outcome, phase="shipping")
        assert attempt is not None
        assert attempt.error.startswith("round_ceiling_exhausted:")
        task.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert not DeferredQuestion.objects.filter(parked_task=task).exists()

    def test_a_standing_coordinator_is_offered_again_past_the_continuation_bound(self) -> None:
        ticket = Ticket.objects.create(issue_url=factory_row_anchor(overlay="t3-teatree", phase="coordinating"))
        session = Session.objects.create(ticket=ticket, agent_id="agent-1")
        task = Task.objects.create(ticket=ticket, session=session, phase="coordinating")
        outcome = HarnessOutcome("still watching", None, None, round_handoff="round ceiling")

        for _ in range(MAX_ROUND_CONTINUATIONS + 2):
            task.claim(claimed_by="test-worker", claimed_by_session="session-1")
            attempt = outcome_failure(task, outcome, phase="coordinating")
            assert attempt is not None
            assert attempt.error.startswith("limit_parked: round ceiling")
            task.refresh_from_db()
            assert task.status == Task.Status.PENDING

    def test_a_persons_standing_conversation_still_ends_at_the_continuation_bound(self) -> None:
        anchor = standing_conversation_anchor(overlay="t3-teatree", phase="coordinating", requester="U0PERSON")
        ticket = Ticket.objects.create(issue_url=anchor)
        session = Session.objects.create(ticket=ticket, agent_id="agent-1")
        task = Task.objects.create(ticket=ticket, session=session, phase="coordinating")
        outcome = HarnessOutcome("still talking", None, None, round_handoff="round ceiling")

        for _ in range(MAX_ROUND_CONTINUATIONS + 1):
            task.claim(claimed_by="test-worker", claimed_by_session="session-1")
            attempt = outcome_failure(task, outcome, phase="coordinating")

        assert attempt is not None
        assert attempt.error.startswith("round_ceiling_exhausted:")

    def test_only_a_coding_task_out_of_rounds_over_a_published_branch_is_handed_on_to_testing(self) -> None:
        cases = (("coding", True, True), ("coding", False, False), ("shipping", True, False))
        outcome = HarnessOutcome("lint is green again", None, None, tool_calls=4, round_handoff="round ceiling")
        for phase, published, handed in cases:
            with self.subTest(phase=phase, published=published):
                task = _task()
                Task.objects.filter(pk=task.pk).update(phase=phase)
                task.refresh_from_db()
                Worktree.objects.create(ticket=task.ticket, repo_path="repo", branch="factory/1-topic")
                for _ in range(MAX_ROUND_CONTINUATIONS):
                    task.claim(claimed_by="test-worker", claimed_by_session="session-1")
                    outcome_failure(task, outcome, phase=phase)
                task.claim(claimed_by="test-worker", claimed_by_session="session-1")

                with (
                    patch.object(runner_outcomes, "proved_published", return_value=published) as read,
                    patch.object(attempt_recorder, "record_result_envelope") as recorder,
                ):
                    attempt = outcome_failure(task, outcome, phase=phase)

                assert read.called is (phase == "coding")
                assert recorder.called is handed
                if handed:
                    assert attempt is recorder.return_value
                    assert recorder.call_args.kwargs["phase"] == "coding"
                    assert "goes on to testing" in recorder.call_args.args[1]["summary"]
                else:
                    assert attempt is not None
                    assert attempt.error.startswith("round_ceiling_exhausted:")


def _coordinating_task(*, asker_level: str) -> Task:
    ticket = standing_conversation(
        origin=WorkOrigin.coordinator_restart("t3-teatree", text="serve"), phase=COORDINATING_PHASE
    )
    session = Session.objects.create(ticket=ticket, agent_id="agent-1")
    return Task.objects.create(
        ticket=ticket, session=session, phase=COORDINATING_PHASE, slack_origin={"asker_level": asker_level}
    )


class TestTheResidentCoordinatorIsNeverStoppedAtARoundBoundary(TestCase):
    def test_the_coordinators_standing_row_is_a_loop_row_and_its_pushed_rounds_do_not_interrupt_the_run(self) -> None:
        task = _coordinating_task(asker_level="admin")
        harness = _Harness(_four_rounds(), hooks=False)

        outcome = _drive(task, harness)

        assert is_loop_row_url(task.ticket.issue_url)
        assert harness.session is not None
        assert not harness.session.interrupted
        assert outcome.round_handoff == ""
        assert "still going" in outcome.agent_text

    def test_a_colleagues_coordinator_on_the_same_row_is_still_stopped_at_the_round_boundary(self) -> None:
        task = _coordinating_task(asker_level="colleague")
        harness = _Harness(_four_rounds(), hooks=False)

        outcome = _drive(task, harness)

        assert harness.session is not None
        assert harness.session.interrupted
        assert f"{PUSHED_ROUND_CEILING} rounds" in outcome.round_handoff


class _IdleThenPush(InterruptibleSession):
    def __init__(self) -> None:
        super().__init__([], session_id=_SESSION)
        self.prompts: list[str] = []

    async def follow_up(self, prompt: str) -> None:
        self.prompts.append(prompt)

    async def receive_response(self) -> AsyncIterator[Any]:
        if self.prompts:
            for message in _push("late-push"):
                yield message
        yield assistant_text("turn")
        yield result_message(session_id=_SESSION, result="turn")


def _drive_with_idle_policy(session: _IdleThenPush, *, idle_counts_against_runtime: bool) -> HarnessOutcome:
    runtime = HeartbeatRuntime(
        watchdog=LoopWatchdog(max_runtime_seconds=60),
        heartbeat_interval=0.005,
        renew_lease=lambda _task: None,
        drain_reason=lambda: "",
        idle_policy=IdlePolicy(
            window_seconds=10.0, max_turns=1, idle_counts_against_runtime=idle_counts_against_runtime
        ),
    )
    return asyncio.run(
        drive_with_heartbeat(
            Task(pk=_IDLE_TASK_PK, phase="shipping"),
            "p",
            ClaudeAgentOptions(),
            OneSessionHarness(session),
            runtime=runtime,
        )
    )


@pytest.mark.parametrize(("idle_counts_against_runtime", "stopped"), [(True, True), (False, False)])
def test_idle_time_is_left_out_of_the_ceiling_exactly_when_the_runs_idle_policy_leaves_it_out(
    *, idle_counts_against_runtime: bool, stopped: bool
) -> None:
    session = _IdleThenPush()
    with patch.object(round_ceiling, "WORK_CEILING_SECONDS", 0.5), ThreadPoolExecutor(1) as worker:
        driven = worker.submit(
            _drive_with_idle_policy, session, idle_counts_against_runtime=idle_counts_against_runtime
        )
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not any(row["state"] == "idle" for row in shared_registry().sessions()):
            time.sleep(0.005)
        time.sleep(1.0)
        facts = shared_registry().facts(_IDLE_TASK_PK)
        assert facts is not None
        asyncio.run(
            shared_registry().follow_up(
                _IDLE_TASK_PK,
                "continue",
                command_id="after-the-wait",
                wait=0.1,
                fence=LiveFence(facts["attempt"], facts["generation"]),
            )
        )
        outcome = driven.result(timeout=10)

    assert bool(outcome.round_handoff) is stopped

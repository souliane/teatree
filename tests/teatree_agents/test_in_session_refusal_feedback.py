"""A refusal the agent can still fix goes back to the session that is still open, not into a new run."""

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator, Iterator, Sequence
from dataclasses import replace
from functools import partial
from typing import cast
from unittest.mock import patch

import pytest
from claude_agent_sdk import ClaudeAgentOptions, HookMatcher

from teatree.agents.attempt_recorder import AttemptUsage, pre_record_verdict
from teatree.agents.compaction_guard import COMPACTION_BLOCKED_REASON, CompactionGuard, GuardedHarness
from teatree.agents.harness import ClaudeSdkHarness
from teatree.agents.harness_registry import HarnessCapabilities
from teatree.agents.live_control import LiveSessionController, LiveTask
from teatree.agents.live_idle import IdleWindowBudget, hold_idle_window
from teatree.agents.runner_heartbeat import HeartbeatRuntime, drive_with_heartbeat
from teatree.agents.runner_interruption import CeilingSalvage
from teatree.agents.runner_outcomes import outcome_envelope, record_outcome, record_success
from teatree.agents.runner_refusal_feedback import refusal_follow_up
from teatree.agents.runner_stream import HarnessOutcome, StreamCapture
from teatree.agents.runner_usage import DispatchProvenance, _attempt_usage
from teatree.agents.runner_watchdog import LoopWatchdog
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.modelkit.question_card import CardOption, QuestionCard
from teatree.core.models import LeaseLostError, Session, Task, TaskAttempt, Ticket
from tests._merge_chain_fixtures import planned_ticket
from tests._routed_dispatch_kit import ScriptedSession, SdkMessage, result_message, text_message, tool_call_message

PHASE = "shipping"
VALID = '{"summary": "pushed", "commands_executed": ["git push"]}'
NO_EVIDENCE = '{"summary": "pushed"}'
OUTAGE = '{"summary": "Unable to connect to API", "commands_executed": ["git push"]}'
BOGUS_KEY = '{"summary": "pushed", "commands_executed": ["git push"], "invented": 1}'
SALVAGEABLE_STOP = (
    '{"summary": "pushed", "commands_executed": ["git push"], "needs_user_input": true, "user_input_kind": "x"}'
)


type Turn = Sequence[SdkMessage | Exception]


class _FollowUpSession(ScriptedSession):
    def __init__(self, turns: Sequence[Turn]) -> None:
        super().__init__(())
        self._turns = iter(turns)
        self._current: Turn = ()
        self.guard = CompactionGuard()

    async def query(self, prompt: str) -> None:
        await super().query(prompt)
        self._current = next(self._turns)

    async def follow_up(self, prompt: str) -> None:
        await self.query(prompt)

    async def receive_response(self) -> AsyncIterator[SdkMessage]:
        for message in self._current:
            if isinstance(message, Exception):
                raise message
            yield message


class _Harness:
    capabilities = HarnessCapabilities(hooks=False, mcp=False, server_resume=True)

    def __init__(self, session: _FollowUpSession) -> None:
        self.session = session

    @contextlib.asynccontextmanager
    async def open(self, _options: object) -> AsyncIterator[_FollowUpSession]:
        yield self.session


def _turn(reply: str, *, error: bool = False) -> list[SdkMessage]:
    return [tool_call_message(), text_message(reply), result_message(is_error=error)]


def _billed_turn(reply: str, *, tokens: int, cost: float, requests: int = 1) -> list[SdkMessage]:
    billed = replace(
        result_message(),
        num_turns=requests,
        total_cost_usd=cost,
        usage={
            "input_tokens": tokens,
            "output_tokens": tokens // 10,
            "per_request": [{"model": "m"}] * requests,
        },
    )
    return [tool_call_message(), text_message(reply), billed]


def _claimed_task(phase: str = PHASE, state: Ticket.State = Ticket.State.PR_OPENED) -> Task:
    ticket = Ticket.objects.create(overlay="t3-teatree", role=Ticket.Role.AUTHOR, state=state)
    task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase=phase)
    task.claim(claimed_by="loop-slot")
    return task


def _runtime(**overrides: object) -> HeartbeatRuntime:
    quiet = {
        "watchdog": LoopWatchdog(max_runtime_seconds=3600),
        "heartbeat_interval": 60,
        "renew_lease": lambda _task: None,
        "drain_reason": lambda: "",
    }
    return HeartbeatRuntime(**{**quiet, **overrides})


def _drive_session[S: _FollowUpSession](
    task: Task,
    session: S,
    *,
    runtime: HeartbeatRuntime,
    checked: bool = True,
    lane: str = "claude_sdk",
    harness: type[_Harness] = _Harness,
) -> tuple[HarnessOutcome, S]:
    check = partial(refusal_follow_up, task, phase=PHASE, harness=lane, route_candidate_index=None)
    guarded = GuardedHarness(
        harness=harness(session),
        guard=session.guard,
        name=lane,
        refusal_check=check if checked else None,
    )
    outcome = asyncio.run(drive_with_heartbeat(task, "brief", ClaudeAgentOptions(), guarded, runtime=runtime))
    return outcome, session


def _drive(
    task: Task, *turns: Turn, checked: bool = True, lane: str = "claude_sdk"
) -> tuple[HarnessOutcome, _FollowUpSession]:
    return _drive_session(task, _FollowUpSession(turns), runtime=_runtime(), checked=checked, lane=lane)


def _recorded(task: Task, outcome: HarnessOutcome) -> TaskAttempt:
    salvage = CeilingSalvage(phase=PHASE, lane="", provenance=DispatchProvenance())
    return record_outcome(task, outcome, ClaudeSdkHarness(), salvage)


@contextlib.contextmanager
def _unlanded_until_the_repair(session: _FollowUpSession) -> Iterator[None]:
    unlanded = "landing_unverified: no new commit on 12-fix-it — HEAD has not advanced past the base"

    def landing(_task: Task, *, phase: str, result: object, routed: bool = False) -> str:
        return "" if len(session.prompts) > 1 else unlanded

    with patch("teatree.agents.attempt_recorder.landing_verification_error", landing):
        yield


class _CompactionStopsRepairSession(_FollowUpSession):
    """The repair commits (a tool call), then the compaction guard stops the run before any result."""

    def __init__(self, first_turn: Turn) -> None:
        super().__init__([first_turn, [tool_call_message()]])

    async def receive_response(self) -> AsyncIterator[SdkMessage]:
        if len(self.prompts) > 1:
            self.guard.triggers.append("auto")
        async for message in super().receive_response():
            yield message


class _StallingRepairSession(_FollowUpSession):
    """The first turn is scripted; a repair then streams nothing until interrupted and ends without a result."""

    def __init__(self, first_turn: Turn) -> None:
        super().__init__([first_turn, ()])
        self.interrupted = asyncio.Event()

    async def receive_response(self) -> AsyncIterator[SdkMessage]:
        if len(self.prompts) > 1:
            await self.interrupted.wait()
            return
        async for message in super().receive_response():
            yield message

    async def interrupt(self) -> None:
        self.interrupted.set()


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("threads_share_the_test_database")
class TestATestingResultWithNoPassingRunIsCorrectedInItsSession:
    FAILING = '{"summary": "one fails", "tests_run": [{"name": "tests/test_b.py::test_b", "passed": false}]}'
    PASSING = '{"summary": "green", "tests_run": [{"name": "tests/test_b.py::test_b", "passed": true}]}'

    def _drive_testing(self, *turns: Turn) -> tuple[Task, HarnessOutcome, _FollowUpSession]:
        ticket = planned_ticket(Ticket.State.CODED)
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="testing")
        task.claim(claimed_by="loop-slot")
        with patch.dict(globals(), {"PHASE": "testing"}):
            outcome, session = _drive(task, *turns)
        return task, outcome, session

    def test_the_agent_is_told_what_the_result_lacks_and_the_fixed_result_advances_the_ticket(self) -> None:
        task, outcome, session = self._drive_testing(_turn(self.FAILING), _turn(self.PASSING))

        assert len(session.prompts) == 2
        assert "the testing result records no passing run" in session.prompts[1]
        assert "tests/test_b.py::test_b" in session.prompts[1]
        assert outcome.settled_refusals == ("recording_refused",)

        attempt = record_success(task, outcome, phase="testing")

        task.ticket.refresh_from_db()
        assert attempt.error == ""
        assert task.ticket.state == Ticket.State.TESTED
        assert list(Task.objects.filter(ticket=task.ticket, phase="testing")) == [task]

    def test_a_result_that_stays_refused_fails_its_own_task_and_creates_no_other(self) -> None:
        task, outcome, session = self._drive_testing(_turn(self.FAILING), _turn(self.FAILING))

        assert len(session.prompts) == 2

        attempt = record_success(task, outcome, phase="testing")

        task.refresh_from_db()
        assert "the testing result records no passing run" in attempt.error
        assert task.status == Task.Status.FAILED
        assert list(Task.objects.filter(ticket=task.ticket)) == [task]


class _CommandSession(_FollowUpSession):
    """The first turn leaves a command running, whose end starts the next turn unless the command never ends."""

    def __init__(self, turns: Sequence[Turn], *, ends: bool = True) -> None:
        super().__init__(turns)
        self.ends = ends
        self.hooks: dict[str, list[HookMatcher]] = {}
        self.reads = 0
        self.answered = 0

    async def receive_response(self) -> AsyncIterator[SdkMessage]:
        self.reads += 1
        if self.answered == len(self.prompts):
            if not self.ends:
                await asyncio.Event().wait()
            self._current = next(self._turns)
        self.answered = len(self.prompts)
        command = {"id": "s1", "type": "shell", "status": "running", "description": "the tests"}
        for hook in (hook for matcher in self.hooks["Stop"] for hook in matcher.hooks):
            await hook({"background_tasks": [command] if self.reads == 1 else []}, None, {"signal": None})
        async for message in super().receive_response():
            yield message


class _HookedHarness(_Harness):
    capabilities = HarnessCapabilities(hooks=True, mcp=False, server_resume=True)

    @contextlib.asynccontextmanager
    async def open(self, options: ClaudeAgentOptions) -> AsyncIterator[_FollowUpSession]:
        cast("_CommandSession", self.session).hooks = cast("dict[str, list[HookMatcher]]", options.hooks)
        yield self.session


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("threads_share_the_test_database")
class TestATurnThatWaitsForItsCommandIsNotRefused:
    def test_the_turn_that_the_end_of_the_command_starts_gives_the_result(self) -> None:
        session = _CommandSession([_turn("the tests still run"), _turn(VALID)])

        outcome, _ = _drive_session(_claimed_task(), session, runtime=_runtime(), harness=_HookedHarness)

        assert (session.prompts, outcome.settled_refusals) == (["brief"], ())
        assert VALID in outcome.agent_text

    def test_a_command_that_outlasts_the_wait_brings_the_refusal(self) -> None:
        session = _CommandSession([_turn("the server runs"), _turn(VALID)], ends=False)

        with patch("teatree.agents.live_idle.COMMAND_WAIT_SECONDS", 0.0):
            outcome, _ = _drive_session(_claimed_task(), session, runtime=_runtime(), harness=_HookedHarness)

        assert len(session.prompts) == 2
        assert outcome.settled_refusals == ("no_result_envelope",)

    def test_a_run_that_is_told_to_stop_waits_no_longer(self) -> None:
        session = _CommandSession([_turn("the server runs")], ends=False)
        drains = _runtime(heartbeat_interval=0.05, drain_reason=lambda: "deploy" if session.reads > 1 else "")

        outcome, _ = _drive_session(_claimed_task(), session, runtime=drains, harness=_HookedHarness)

        assert (session.prompts, outcome.checkpointed) == (["brief"], True)


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("threads_share_the_test_database")
class TestARefusalTheAgentCanFixGoesBackToTheOpenSession:
    def test_missing_evidence_becomes_a_follow_up_turn_and_the_fixed_result_is_recorded(self) -> None:
        task = _claimed_task()
        outcome, session = _drive(task, _turn(NO_EVIDENCE), _turn(VALID))

        assert len(session.prompts) == 2
        assert "missing required evidence" in session.prompts[1]
        assert outcome.settled_refusals == ("evidence_missing",)

        attempt = record_success(task, outcome, phase=PHASE)

        assert attempt.error == ""
        assert attempt.result["in_session_refusals"] == ["evidence_missing"]
        assert attempt.result["commands_executed"] == ["git push"]

    def test_a_schema_refusal_is_fed_back_by_name(self) -> None:
        task = _claimed_task()
        outcome, session = _drive(task, _turn(BOGUS_KEY), _turn(VALID))

        assert "invented" in session.prompts[1]
        assert outcome.settled_refusals == ("result_schema_invalid",)

    def test_a_valid_result_sends_no_follow_up(self) -> None:
        task = _claimed_task()
        outcome, session = _drive(task, _turn(VALID))

        assert session.prompts == ["brief"]
        assert outcome.settled_refusals == ()

    def test_a_result_the_recorder_would_salvage_sends_no_follow_up(self) -> None:
        task = _claimed_task()
        _outcome, session = _drive(task, _turn(SALVAGEABLE_STOP), _turn(VALID))

        assert session.prompts == ["brief"]

    def test_prose_with_no_envelope_is_asked_for_the_envelope(self) -> None:
        task = _claimed_task()
        outcome, session = _drive(task, _turn("all done"), _turn(VALID))

        assert len(session.prompts) == 2
        assert outcome.settled_refusals == ("no_result_envelope",)

    def test_the_same_refusal_twice_stops_after_one_follow_up_and_the_recorder_still_refuses(self) -> None:
        task = _claimed_task()
        outcome, session = _drive(task, _turn(NO_EVIDENCE), _turn(NO_EVIDENCE))

        assert len(session.prompts) == 2

        attempt = record_success(task, outcome, phase=PHASE)

        assert attempt.error.startswith("missing required evidence")
        assert attempt.result["in_session_refusals"] == ["evidence_missing"]
        task.refresh_from_db()
        assert task.status == Task.Status.FAILED

    def test_an_environment_fault_is_left_to_the_retry_path(self) -> None:
        task = _claimed_task()
        _outcome, session = _drive(task, _turn(OUTAGE), _turn(VALID))

        assert session.prompts == ["brief"]

    def test_a_conversation_that_filled_its_window_is_left_to_a_new_seat(self) -> None:
        task = _claimed_task()
        window = {"claude-opus-4-8": {"contextWindow": 200_000, "inputTokens": 1}}
        refused = HarnessOutcome(
            agent_text=NO_EVIDENCE,
            result_message=replace(result_message(), model_usage=window),
            stuck_reason=None,
            tool_calls=1,
            context_tokens=200_000,
        )

        ask = partial(refusal_follow_up, task, phase=PHASE, harness="claude_sdk", route_candidate_index=None)
        assert ask(refused) is None
        assert ask(replace(refused, context_tokens=199_999)) is not None

    def test_a_large_conversation_with_room_in_its_window_is_told_its_refusal(self) -> None:
        task = _claimed_task()
        window = {"claude-opus-4-8": {"contextWindow": 1_000_000, "inputTokens": 1}}
        refused = HarnessOutcome(
            agent_text=NO_EVIDENCE,
            result_message=replace(result_message(), model_usage=window),
            stuck_reason=None,
            tool_calls=1,
            context_tokens=200_001,
        )

        ask = partial(refusal_follow_up, task, phase=PHASE, harness="claude_sdk", route_candidate_index=None)
        assert ask(refused) is not None

    def test_a_dispatch_that_carries_no_check_sends_no_follow_up(self) -> None:
        task = _claimed_task()
        _outcome, session = _drive(task, _turn(NO_EVIDENCE), _turn(VALID), checked=False)

        assert session.prompts == ["brief"]

    def test_a_run_that_ended_in_error_is_not_nudged(self) -> None:
        task = _claimed_task()
        _outcome, session = _drive(task, _turn(NO_EVIDENCE, error=True))

        assert session.prompts == ["brief"]


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("threads_share_the_test_database")
class TestARepairIsAccountedForWhereverItEnds:
    def test_a_repair_that_breaks_while_streaming_fails_the_attempt_and_keeps_what_it_did(self) -> None:
        task = _claimed_task()
        crash = [tool_call_message(), text_message(VALID), RuntimeError("stream broke")]
        outcome, _session = _drive(task, _turn(NO_EVIDENCE), crash)

        assert outcome.stuck_reason == "follow-up turn failed: RuntimeError"
        assert outcome.tool_calls == 2
        assert outcome.settled_refusals == ("evidence_missing",)

        attempt = _recorded(task, outcome)

        assert "follow-up turn failed" in attempt.error
        assert attempt.result["in_session_refusals"] == ["evidence_missing"]
        task.refresh_from_db()
        assert task.status == Task.Status.FAILED

    def test_a_repair_that_breaks_after_the_work_landed_is_not_recorded_as_the_earlier_result(self) -> None:
        task = _claimed_task()
        session = _FollowUpSession([_turn(VALID), [tool_call_message(), RuntimeError("stream broke")]])

        with _unlanded_until_the_repair(session):
            outcome, _ = _drive_session(task, session, runtime=_runtime())
            attempt = _recorded(task, outcome)

        assert outcome.settled_refusals == ("landing_unverified",)
        assert "follow-up turn failed" in attempt.error
        assert attempt.result["in_session_refusals"] == ["landing_unverified"]
        task.refresh_from_db()
        assert task.status == Task.Status.FAILED

    @pytest.mark.parametrize(
        ("terminal", "named"),
        [
            pytest.param(replace(result_message(is_error=True), subtype="error_max_turns"), "turn ceiling", id="turns"),
            pytest.param(replace(result_message(), subtype="error_max_turns"), "turn ceiling", id="turns-unflagged"),
            pytest.param(
                replace(result_message(is_error=True, result="prompt is too long"), subtype="error_during_execution"),
                "context_exhausted",
                id="context",
            ),
        ],
    )
    def test_a_repair_that_ends_on_a_failed_result_after_the_work_landed_is_not_recorded_as_the_earlier_result(
        self, terminal: SdkMessage, named: str
    ) -> None:
        task = _claimed_task()
        session = _FollowUpSession([_turn(VALID), [tool_call_message(), terminal]])

        with _unlanded_until_the_repair(session):
            outcome, _ = _drive_session(task, session, runtime=_runtime())
            attempt = _recorded(task, outcome)

        assert outcome.settled_refusals == ("landing_unverified",)
        assert named in attempt.error
        assert attempt.result["in_session_refusals"] == ["landing_unverified"]
        task.refresh_from_db()
        assert task.status == Task.Status.FAILED

    def test_a_repair_the_compaction_guard_stops_after_the_work_landed_is_not_recorded_as_the_earlier_result(
        self,
    ) -> None:
        task = _claimed_task()
        session = _CompactionStopsRepairSession(_turn(VALID))

        with _unlanded_until_the_repair(session):
            outcome, _ = _drive_session(task, session, runtime=_runtime())
            attempt = _recorded(task, outcome)

        assert outcome.compaction_stopped
        assert attempt.error == COMPACTION_BLOCKED_REASON
        assert attempt.result["in_session_refusals"] == ["landing_unverified"]
        task.refresh_from_db()
        assert task.status == Task.Status.FAILED

    def test_an_operator_turn_that_breaks_after_a_settled_repair_keeps_the_repaired_result(self) -> None:
        task = _claimed_task()
        session = _FollowUpSession([[RuntimeError("stream broke")]])
        capture, live, _finished = _idle_scene(session)
        capture.observe(text_message(VALID))
        repaired = replace(capture.outcome(), settled_refusals=("evidence_missing",))

        async def run() -> HarnessOutcome:
            held = asyncio.create_task(
                hold_idle_window(session, capture, live, repaired, budget=IdleWindowBudget(2, None))
            )
            await asyncio.sleep(0.05)
            await live.follow_up("operator says", command_id="op-1", wait=1)
            return await held

        outcome = asyncio.run(run())
        attempt = _recorded(task, outcome)

        assert outcome.stuck_reason == "follow-up turn failed: RuntimeError"
        assert attempt.error == ""
        task.refresh_from_db()
        assert task.status == Task.Status.COMPLETED

    def test_a_deploy_drain_during_a_repair_parks_the_run_to_resume_it(self) -> None:
        task = _claimed_task()
        session = _StallingRepairSession(_turn(NO_EVIDENCE))
        runtime = _runtime(heartbeat_interval=0.01, drain_reason=lambda: "deploy" if len(session.prompts) > 1 else "")

        outcome, _ = _drive_session(task, session, runtime=runtime)
        attempt = _recorded(task, outcome)

        assert outcome.checkpointed
        assert outcome.settled_refusals == ("evidence_missing",)
        assert attempt.result["in_session_refusals"] == ["evidence_missing"]
        task.refresh_from_db()
        assert task.status == Task.Status.PENDING, "a parked run resumes; a failed one halts"

    def test_a_lost_lease_during_a_repair_is_recorded_as_a_lost_lease_not_a_failed_repair(self) -> None:
        task = _claimed_task()
        session = _StallingRepairSession(_turn(NO_EVIDENCE))

        def renew(_task: Task) -> None:
            if len(session.prompts) > 1:
                msg = "lease lost for task: claim moved on"
                raise LeaseLostError(msg)

        outcome, _ = _drive_session(task, session, runtime=_runtime(heartbeat_interval=0.01, renew_lease=renew))
        with patch("teatree.agents.runner_interruption.phase_landing_evidence", return_value="its PR is open"):
            attempt = _recorded(task, outcome)

        assert outcome.lease_lost
        assert attempt.error == ""
        assert "phase landed despite a lost lease" in attempt.result["summary"]
        assert attempt.result["in_session_refusals"] == ["evidence_missing"]

    def test_each_distinct_refusal_gets_one_follow_up_even_when_an_earlier_one_comes_back(self) -> None:
        task = _claimed_task()
        outcome, session = _drive(task, _turn(NO_EVIDENCE), _turn(BOGUS_KEY), _turn(NO_EVIDENCE), _turn(VALID))

        assert len(session.prompts) == 3
        assert outcome.settled_refusals == ("evidence_missing", "result_schema_invalid")
        assert record_success(task, outcome, phase=PHASE).error.startswith("missing required evidence")

    def test_a_repair_adds_the_rejected_turns_spend_on_a_lane_that_reports_each_turn(self) -> None:
        task = _claimed_task()
        rejected = _billed_turn(NO_EVIDENCE, tokens=1000, cost=0.5)
        repair = _billed_turn(VALID, tokens=300, cost=0.2, requests=2)
        outcome, _session = _drive(task, rejected, repair, lane="pydantic_ai")

        usage = _attempt_usage(outcome.result_message)

        assert (usage.input_tokens, usage.output_tokens, usage.num_turns) == (1300, 130, 3)
        assert usage.cost_usd == pytest.approx(0.7)
        assert len(usage.usage_per_request) == 3

    def test_a_repair_keeps_the_running_cost_a_claude_session_reports_and_adds_its_tokens(self) -> None:
        task = _claimed_task()
        rejected = _billed_turn(NO_EVIDENCE, tokens=1000, cost=0.5)
        repair = _billed_turn(VALID, tokens=300, cost=0.7)
        outcome, _session = _drive(task, rejected, repair, lane="claude_sdk")

        usage = _attempt_usage(outcome.result_message)

        assert usage.input_tokens == 1300
        assert usage.cost_usd == pytest.approx(0.7)


def _idle_scene(session: _FollowUpSession) -> tuple[StreamCapture, LiveSessionController, HarnessOutcome]:
    capture = StreamCapture()
    capture.observe(result_message())
    live = LiveSessionController(LiveTask(7, 3, "coding", "claude_sdk", "m"), capture)
    live.bind(session)
    return capture, live, capture.outcome()


class TestRepairTurnsAndOperatorTurnsShareTheFourTurnBudget:
    @pytest.mark.parametrize(("repairs", "window_opens"), [(3, True), (4, False)])
    def test_the_idle_window_opens_only_while_a_turn_of_the_four_remains(
        self, repairs: int, *, window_opens: bool
    ) -> None:
        session = _FollowUpSession([_turn(VALID)])
        capture, live, finished = _idle_scene(session)
        spent = replace(finished, settled_refusals=("evidence_missing",) * repairs)

        async def run() -> bool:
            held = asyncio.create_task(
                hold_idle_window(session, capture, live, spent, budget=IdleWindowBudget(0.3, None))
            )
            await asyncio.sleep(0.05)
            opened = live.idle
            await held
            return opened

        assert asyncio.run(run()) is window_opens

    def test_an_operator_follow_up_after_a_repair_keeps_the_refusals_the_repair_settled(self) -> None:
        session = _FollowUpSession([_turn(VALID)])
        capture, live, finished = _idle_scene(session)
        repaired = replace(finished, settled_refusals=("evidence_missing",))

        async def run() -> HarnessOutcome:
            held = asyncio.create_task(
                hold_idle_window(session, capture, live, repaired, budget=IdleWindowBudget(2, None))
            )
            await asyncio.sleep(0.05)
            await live.follow_up("operator says", command_id="op-1", wait=1)
            return await held

        assert asyncio.run(run()).settled_refusals == ("evidence_missing",)


_CARD = QuestionCard(
    decision=AdminDecision.ARCHITECTURE,
    checked=("The sub-agent start was denied by the current route.",),
    blocker="Only the owner can choose.",
    why="The answer changes what the factory does next.",
    options=(CardOption("Yes", "I go ahead.", recommended=True), CardOption("No", "I leave it as it is.")),
)
ACCESS_DENIED_STOP = {
    "summary": "Current route denied the start.",
    "needs_user_input": True,
    "user_input_reason": "May I start the sub-agent again?",
    "user_input_kind": "credentials",
    "user_input_checked": list(_CARD.checked),
    "user_input_card": {"why": _CARD.why, "blocker": _CARD.blocker, "options": _CARD.option_dicts()},
}
BLOCKED_BEFORE_EDITS = {"summary": "stuck", "needs_user_input": True, "user_input_reason": "I need a hand"}


def _finished(stop: dict[str, object]) -> HarnessOutcome:
    return HarnessOutcome(agent_text=json.dumps(stop), result_message=result_message(), stuck_reason=None, tool_calls=1)


@pytest.mark.django_db
class TestTheLiveCheckCarriesTheDispatchTheRecorderRecordsFor:
    def test_a_routed_access_denied_stop_is_left_to_fail_over_to_the_next_candidate(self) -> None:
        task = _claimed_task()
        finished = _finished(ACCESS_DENIED_STOP)
        recorded = pre_record_verdict(
            task,
            outcome_envelope(task, finished, phase=PHASE).result,
            phase=PHASE,
            usage=AttemptUsage(selected_harness="claude_sdk", route_candidate_index=0, tool_calls=1),
            envelope_parsed=True,
        )

        ask = partial(refusal_follow_up, task, finished, phase=PHASE, harness="claude_sdk")

        assert recorded.error == "result_error: routed agent access denied"
        assert ask(route_candidate_index=0) is None

    def test_a_routed_stop_before_any_edit_gets_the_refusal_the_recorder_would_record(self) -> None:
        task = _claimed_task("debugging", Ticket.State.WORK_STARTED)
        finished = _finished(BLOCKED_BEFORE_EDITS)

        ask = partial(refusal_follow_up, task, finished, phase="debugging", harness="claude_sdk")

        routed = ask(route_candidate_index=0)
        assert routed is not None
        assert routed.kind == "landing_unverified"
        assert "blocked before edits" in routed.error
        assert ask(route_candidate_index=None) is None

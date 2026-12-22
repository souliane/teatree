"""Only a clean capable session enters the bounded idle window."""

import asyncio
from collections.abc import AsyncIterator
from dataclasses import replace
from time import monotonic
from typing import cast

import pytest
from claude_agent_sdk import AssistantMessage, ResultMessage, TextBlock
from django.test import TestCase

from teatree.agents.claude_sdk_session import ClaudeSdkSession
from teatree.agents.harness import HarnessSession, PydanticAiHarnessSession
from teatree.agents.live_control import (
    MAX_PENDING_INPUTS,
    ControlOutcome,
    FollowUpSession,
    LiveSessionController,
    LiveTask,
    RejectCode,
)
from teatree.agents.live_idle import IdlePolicy, IdleWindowBudget, can_idle, hold_idle_window, idle_policy_for
from teatree.agents.pydantic_ai_steering import SteerablePydanticAiSession
from teatree.agents.runner_stream import HarnessOutcome, StreamCapture
from teatree.core.models import ConfigSetting
from tests.teatree_agents._sdk_fake import assistant_text, result_message


class _CapableSession:
    async def follow_up(self, prompt: str) -> None:
        return None


def test_the_steerable_session_classes_of_every_harness_support_a_follow_up_turn() -> None:
    assert issubclass(ClaudeSdkSession, FollowUpSession)
    assert issubclass(SteerablePydanticAiSession, FollowUpSession)
    assert not issubclass(PydanticAiHarnessSession, FollowUpSession)


def _controller(capture: StreamCapture) -> LiveSessionController:
    live = LiveSessionController(LiveTask(7, 3, "coding", "claude_sdk", "m"), capture)
    live.bind(_CapableSession())
    return live


def test_a_clean_capable_result_can_enter_idle() -> None:
    capture = StreamCapture()
    capture.observe(result_message())
    live = _controller(capture)

    assert can_idle(_CapableSession(), capture.outcome(), live)


def test_an_error_result_or_round_handoff_cannot_enter_idle() -> None:
    capture = StreamCapture()
    capture.observe(result_message(is_error=True))
    live = _controller(capture)

    assert not can_idle(_CapableSession(), capture.outcome(), live)
    capture.observe(result_message(is_error=False))
    assert not can_idle(_CapableSession(), replace(capture.outcome(), round_handoff="next"), live)


@pytest.mark.parametrize("unfit", [{"stuck_reason": "wedged"}, {"compaction_stopped": True}, {"result_message": None}])
def test_a_stuck_compaction_stopped_or_resultless_run_cannot_enter_idle(unfit: dict[str, object]) -> None:
    capture = StreamCapture()
    capture.observe(result_message())
    live = _controller(capture)

    assert not can_idle(_CapableSession(), replace(capture.outcome(), **unfit), live)


def test_a_closed_controller_cannot_enter_idle() -> None:
    capture = StreamCapture()
    capture.observe(result_message())
    live = _controller(capture)
    live.close()

    assert not can_idle(_CapableSession(), capture.outcome(), live)


def test_a_claim_made_before_the_deadline_is_drained_and_a_later_command_is_session_closed() -> None:
    class SlowStartSession(_CapableSession):
        def __init__(self) -> None:
            self.prompts: list[str] = []

        async def follow_up(self, prompt: str) -> None:
            await asyncio.sleep(0.15)
            self.prompts.append(prompt)

        async def receive_response(self) -> AsyncIterator[object]:
            yield assistant_text("second turn")
            yield result_message(result="second turn")

    session = SlowStartSession()
    capture = StreamCapture()
    capture.observe(result_message())
    live = _controller(capture)
    live.bind(session)

    async def run() -> tuple[ControlOutcome, str, RejectCode | None]:
        held = asyncio.create_task(
            hold_idle_window(
                cast("HarnessSession", session), capture, live, capture.outcome(), budget=IdleWindowBudget(0.1, None)
            )
        )
        await asyncio.sleep(0.02)
        receipt = await live.follow_up("claimed in time", command_id="in-time", wait=1)
        outcome = await held
        late = await live.follow_up("too late", command_id="late", wait=1)
        return receipt.outcome, outcome.agent_text, late.code

    receipt_outcome, agent_text, late_code = asyncio.run(run())

    assert receipt_outcome is ControlOutcome.ACCEPTED_NEW_TURN
    assert agent_text.endswith("second turn")
    assert len(session.prompts) == 1
    assert late_code is RejectCode.SESSION_CLOSED


def test_a_session_without_follow_up_closes_after_its_first_result() -> None:
    capture = StreamCapture()
    capture.observe(result_message())
    live = _controller(capture)

    session = cast("HarnessSession", object())
    started = monotonic()
    outcome = asyncio.run(hold_idle_window(session, capture, live, capture.outcome(), budget=IdleWindowBudget(1, None)))

    assert not can_idle(session, outcome, live)
    assert monotonic() - started < 0.1
    assert live.state == "closed"


@pytest.mark.parametrize("failure", ["raise", "timeout"])
def test_a_failed_follow_up_start_is_unknown_and_is_not_retried(failure: str) -> None:
    class FailingSession(_CapableSession):
        def __init__(self) -> None:
            self.starts = 0

        async def follow_up(self, prompt: str) -> None:
            self.starts += 1
            if failure == "raise":
                message = "transport failed"
                raise RuntimeError(message)
            await asyncio.Event().wait()

    session = FailingSession()
    capture = StreamCapture()
    capture.observe(result_message())
    live = _controller(capture)
    live.bind(session)

    async def run() -> tuple[ControlOutcome, RejectCode | None]:
        held = asyncio.create_task(
            hold_idle_window(session, capture, live, capture.outcome(), budget=IdleWindowBudget(0.1, None))
        )
        await asyncio.sleep(0)
        assert live.idle
        receipt = await live.follow_up("again", command_id="one", wait=0.001)
        await held
        late = await live.follow_up("again", command_id="two", wait=0.001)
        return receipt.outcome, late.code

    outcome, late_code = asyncio.run(run())
    assert outcome is ControlOutcome.UNKNOWN_DELIVERY
    assert late_code is RejectCode.SESSION_CLOSED
    assert session.starts == 1


def test_close_during_follow_up_start_does_not_crash_the_driver() -> None:
    entered, release = asyncio.Event(), asyncio.Event()

    class SlowStart(_CapableSession):
        async def follow_up(self, prompt: str) -> None:
            entered.set()
            await release.wait()

        async def receive_response(self) -> AsyncIterator[object]:
            yield result_message(result="second")

    async def run() -> ControlOutcome:
        capture = StreamCapture()
        capture.observe(result_message(result="first"))
        session = SlowStart()
        live = _controller(capture)
        live.bind(session)
        held = asyncio.create_task(
            hold_idle_window(session, capture, live, capture.outcome(), budget=IdleWindowBudget(1, None))
        )
        await asyncio.sleep(0)
        requested = asyncio.create_task(live.follow_up("next", command_id="one", wait=1))
        await entered.wait()
        live.close()
        release.set()
        await held
        return (await requested).outcome

    assert asyncio.run(run()) is ControlOutcome.UNKNOWN_DELIVERY


def test_a_failed_follow_up_drain_is_recorded_as_failed() -> None:
    class BrokenDrain(_CapableSession):
        async def receive_response(self) -> AsyncIterator[object]:
            message = "broken pipe"
            raise RuntimeError(message)
            yield result_message()

    async def run() -> str | None:
        capture = StreamCapture()
        capture.observe(result_message(result="first"))
        session = BrokenDrain()
        live = _controller(capture)
        live.bind(session)
        held = asyncio.create_task(
            hold_idle_window(session, capture, live, capture.outcome(), budget=IdleWindowBudget(0.1, None))
        )
        await asyncio.sleep(0)
        receipt = await live.follow_up("next", command_id="one", wait=1)
        assert receipt.outcome is ControlOutcome.ACCEPTED_NEW_TURN
        return (await held).stuck_reason

    assert asyncio.run(run()) is not None


@pytest.mark.parametrize("failure", ["exception", "no_result"])
def test_failed_follow_up_retains_the_first_result_metadata(failure: str) -> None:
    class FailedTurn(_CapableSession):
        async def receive_response(self) -> AsyncIterator[object]:
            yield assistant_text("partial second turn")
            if failure == "exception":
                message = "broken stream"
                raise RuntimeError(message)

    async def run() -> tuple[ResultMessage | None, str | None]:
        capture = StreamCapture()
        first = result_message(result="first", num_turns=3, total_cost_usd=1.25, usage={"input_tokens": 100})
        capture.observe(first)
        session = FailedTurn()
        live = _controller(capture)
        live.bind(session)
        held = asyncio.create_task(
            hold_idle_window(session, capture, live, capture.outcome(), budget=IdleWindowBudget(0.1, None))
        )
        await asyncio.sleep(0)
        receipt = await live.follow_up("next", command_id="one", wait=1)
        assert receipt.outcome is ControlOutcome.ACCEPTED_NEW_TURN
        outcome = await held
        return outcome.result_message, outcome.stuck_reason

    result, reason = asyncio.run(run())
    assert reason is not None
    assert result is not None
    assert result.num_turns == 3
    assert result.total_cost_usd == pytest.approx(1.25)
    assert result.usage == {"input_tokens": 100}


def test_compaction_stop_in_a_follow_up_prevents_another_idle_window() -> None:
    stopped = False

    class CompactedTurn(_CapableSession):
        async def receive_response(self) -> AsyncIterator[object]:
            nonlocal stopped
            stopped = True
            yield result_message(result="second")

    async def run() -> tuple[bool, str]:
        capture = StreamCapture()
        capture.observe(result_message(result="first"))
        session = CompactedTurn()
        live = _controller(capture)
        live.bind(session)
        held = asyncio.create_task(
            hold_idle_window(
                session,
                capture,
                live,
                capture.outcome(),
                budget=IdleWindowBudget(1, None, lambda: stopped),
            )
        )
        await asyncio.sleep(0)
        receipt = await live.follow_up("next", command_id="one", wait=1)
        assert receipt.outcome is ControlOutcome.ACCEPTED_NEW_TURN
        outcome = await held
        return outcome.compaction_stopped, live.state

    assert asyncio.run(run()) == (True, "closed")


def test_a_streaming_follow_up_is_busy_and_cannot_reuse_the_first_result() -> None:
    entered = asyncio.Event()
    release = asyncio.Event()

    class ResultlessTurn(_CapableSession):
        async def receive_response(self) -> AsyncIterator[object]:
            entered.set()
            await release.wait()
            yield assistant_text("partial")

    async def run() -> tuple[str, object, str | None]:
        capture = StreamCapture()
        capture.observe(result_message(result="first"))
        session = ResultlessTurn()
        live = _controller(capture)
        live.bind(session)
        held = asyncio.create_task(
            hold_idle_window(session, capture, live, capture.outcome(), budget=IdleWindowBudget(0.1, None))
        )
        await asyncio.sleep(0)
        receipt = await live.follow_up("next", command_id="one", wait=1)
        assert receipt.outcome is ControlOutcome.ACCEPTED_NEW_TURN
        await entered.wait()
        state, previous_result = live.state, capture.result_message
        release.set()
        outcome = await held
        return state, previous_result, outcome.stuck_reason

    state, previous_result, failure = asyncio.run(run())
    assert state == "busy"
    assert previous_result is None
    assert failure == "follow-up turn ended without a result"


def _served_by(window: int | None) -> dict[str, dict[str, int]] | None:
    """The ``model_usage`` of a result served by a model whose context window is *window* tokens."""
    return None if window is None else {"m": {"contextWindow": window, "inputTokens": 1}}


class _TurnSession(_CapableSession):
    def __init__(
        self, capture: StreamCapture, *, context_after_turn: int | None = None, window: int | None = None
    ) -> None:
        self.capture = capture
        self.context_after_turn = context_after_turn
        self.window = window
        self.prompts: list[str] = []

    async def follow_up(self, prompt: str) -> None:
        self.prompts.append(prompt)

    async def receive_response(self) -> AsyncIterator[object]:
        if self.context_after_turn is not None:
            self.capture.context_tokens = self.context_after_turn
        yield assistant_text("next turn")
        yield result_message(result="next turn", model_usage=_served_by(self.window))


def _follow_up_after_first_result(
    context_tokens: int, *, context_after_turn: int | None = None, follow_ups: int = 1, window: int | None = None
) -> tuple[list[RejectCode | ControlOutcome], int]:
    async def run() -> tuple[list[RejectCode | ControlOutcome], int]:
        capture = StreamCapture()
        capture.observe(result_message(result="first", model_usage=_served_by(window)))
        capture.context_tokens = context_tokens
        session = _TurnSession(capture, context_after_turn=context_after_turn, window=window)
        live = _controller(capture)
        live.bind(session)
        held = asyncio.create_task(
            hold_idle_window(
                cast("HarnessSession", session), capture, live, capture.outcome(), budget=IdleWindowBudget(1, None)
            )
        )
        verdicts: list[RejectCode | ControlOutcome] = []
        for index in range(follow_ups):
            await asyncio.sleep(0.05)
            receipt = await live.follow_up(f"turn {index}", command_id=f"c{index}", wait=1)
            verdicts.append(receipt.code or receipt.outcome)
        await held
        return verdicts, len(session.prompts)

    return asyncio.run(run())


def test_a_conversation_that_filled_its_model_window_opens_no_idle_window() -> None:
    verdicts, prompts_sent = _follow_up_after_first_result(200_000, window=200_000)

    assert verdicts == [RejectCode.SESSION_CLOSED]
    assert prompts_sent == 0


@pytest.mark.parametrize(
    ("context_tokens", "window"),
    [(199_999, 200_000), (200_001, 1_000_000), (999_999, 1_000_000), (5_000_000, None)],
    ids=["one-under-its-window", "past-200k-on-a-large-window", "one-under-a-large-window", "window-unknown"],
)
def test_no_size_of_ours_closes_the_idle_window_while_the_model_window_has_room(
    context_tokens: int, window: int | None
) -> None:
    verdicts, prompts_sent = _follow_up_after_first_result(context_tokens, window=window)

    assert verdicts == [ControlOutcome.ACCEPTED_NEW_TURN]
    assert prompts_sent == 1


def test_a_follow_up_turn_that_fills_the_window_finishes_and_the_next_window_is_refused() -> None:
    verdicts, prompts_sent = _follow_up_after_first_result(
        100_000, context_after_turn=200_000, follow_ups=2, window=200_000
    )

    assert verdicts == [ControlOutcome.ACCEPTED_NEW_TURN, RejectCode.SESSION_CLOSED]
    assert prompts_sent == 1


@pytest.mark.parametrize(
    ("tokens", "window", "stays_open"),
    [(151_000, 1_000_000, True), (200_001, 1_000_000, True), (1_000_000, 1_000_000, False), (200_000, 200_000, False)],
)
def test_a_session_can_idle_until_its_model_window_is_full(tokens: int, window: int, *, stays_open: bool) -> None:
    capture = StreamCapture()
    capture.observe(result_message(model_usage=_served_by(window)))
    outcome = replace(capture.outcome(), context_tokens=tokens)

    assert can_idle(_CapableSession(), outcome, _controller(capture)) is stays_open


def test_a_coordinating_session_takes_more_than_four_turns_and_closes_once_its_model_window_is_full() -> None:
    class GrowingSession(_CapableSession):
        def __init__(self) -> None:
            self.prompts: list[str] = []

        async def follow_up(self, prompt: str) -> None:
            self.prompts.append(prompt)

        async def receive_response(self) -> AsyncIterator[object]:
            size = 30_000 * (len(self.prompts) + 1)
            yield AssistantMessage(content=[TextBlock(text="turn")], model="m", usage={"input_tokens": size})
            yield result_message(result="turn", model_usage=_served_by(180_000))

    session = GrowingSession()
    capture = StreamCapture()
    capture.observe(AssistantMessage(content=[TextBlock(text="turn")], model="m", usage={"input_tokens": 30_000}))
    capture.observe(result_message(model_usage=_served_by(180_000)))
    live = _controller(capture)
    live.bind(session)
    budget = IdleWindowBudget(None, None, policy=idle_policy_for("coordinating"))

    async def run() -> int:
        held = asyncio.create_task(
            hold_idle_window(cast("HarnessSession", session), capture, live, capture.outcome(), budget=budget)
        )
        accepted = 0
        for index in range(8):
            for _ in range(2000):
                if live.idle or live.state == "closed":
                    break
                await asyncio.sleep(0.005)
            if live.state == "closed":
                break
            receipt = await live.follow_up(f"message {index}", command_id=f"c{index}", wait=1)
            accepted += receipt.outcome is ControlOutcome.ACCEPTED_NEW_TURN
        outcome = await held
        assert outcome.context_tokens == 180_000
        return accepted

    assert asyncio.run(run()) == 5
    assert len(session.prompts) == 5
    assert live.state == "closed"


def test_an_idle_coordinating_session_ends_after_its_idle_limit_and_a_longer_turn_still_finishes() -> None:
    class LongTurnSession(_CapableSession):
        async def receive_response(self) -> AsyncIterator[object]:
            await asyncio.sleep(0.2)
            yield assistant_text("long turn")
            yield result_message(result="long turn")

    session = LongTurnSession()
    capture = StreamCapture()
    capture.observe(result_message())
    live = _controller(capture)
    live.bind(session)

    async def run() -> tuple[ControlOutcome, str]:
        policy = replace(idle_policy_for("coordinating"), window_seconds=0.05)
        budget = IdleWindowBudget(policy.window_seconds, None, policy=policy)
        held = asyncio.create_task(
            hold_idle_window(cast("HarnessSession", session), capture, live, capture.outcome(), budget=budget)
        )
        await asyncio.sleep(0)
        receipt = await live.follow_up("work", command_id="c", wait=1)
        outcome = await asyncio.wait_for(held, 1)
        return receipt.outcome, outcome.agent_text

    receipt_outcome, agent_text = asyncio.run(run())

    assert receipt_outcome is ControlOutcome.ACCEPTED_NEW_TURN
    assert agent_text.endswith("long turn")
    assert live.state == "closed"


class _QueueingSession(_CapableSession):
    def __init__(self) -> None:
        self.prompts: list[str] = []

    async def follow_up(self, prompt: str) -> None:
        self.prompts.append(prompt)

    async def receive_response(self) -> AsyncIterator[object]:
        yield assistant_text("queued answer")
        yield result_message(result="queued answer")


def test_a_follow_up_that_reaches_a_busy_resident_runs_as_its_next_turn_and_says_when_it_started() -> None:
    session = _QueueingSession()
    capture = StreamCapture()
    live = LiveSessionController(LiveTask(7, 3, "coordinating", "claude_sdk", "m"), capture, queues_next_turn=True)
    live.bind(session)
    started: list[str] = []

    async def on_turn_start(command_id: str) -> None:
        await asyncio.sleep(0)
        started.append(command_id)

    async def run() -> tuple[ControlOutcome, ControlOutcome, str]:
        queued = await live.follow_up("from another thread", command_id="other-thread", wait=1)
        retried = await live.follow_up("from another thread", command_id="other-thread", wait=1)
        capture.observe(result_message())
        budget = IdleWindowBudget(None, None, policy=idle_policy_for("coordinating", resident=True))
        held = asyncio.create_task(
            hold_idle_window(
                cast("HarnessSession", session),
                capture,
                live,
                capture.outcome(),
                budget=replace(budget, seconds=0.2, on_turn_start=on_turn_start),
            )
        )
        outcome = await held
        return queued.outcome, retried.outcome, outcome.agent_text

    queued, retried, agent_text = asyncio.run(run())

    assert (queued, retried) == (ControlOutcome.ACCEPTED_NEXT_TURN, ControlOutcome.ACCEPTED_NEXT_TURN)
    assert len(session.prompts) == 1
    assert "from another thread" in session.prompts[0]
    assert started == ["other-thread"]
    assert agent_text.endswith("queued answer")


def _busy_follow_up_codes(*, queues_next_turn: bool) -> tuple[list[RejectCode | None], int]:
    live = LiveSessionController(
        LiveTask(7, 3, "coordinating", "claude_sdk", "m"), StreamCapture(), queues_next_turn=queues_next_turn
    )
    live.bind(_QueueingSession())

    async def run() -> list[RejectCode | None]:
        return [
            (await live.follow_up(f"message {index}", command_id=f"c-{index}", wait=1)).code
            for index in range(MAX_PENDING_INPUTS + 1)
        ]

    return asyncio.run(run()), live.facts()["pending_inputs"]


def test_a_queueing_session_holds_a_bounded_number_of_next_turns() -> None:
    codes, pending = _busy_follow_up_codes(queues_next_turn=True)

    assert codes == [None] * MAX_PENDING_INPUTS + [RejectCode.BACKPRESSURE]
    assert pending == MAX_PENDING_INPUTS


def test_any_other_busy_session_still_refuses_a_follow_up() -> None:
    codes, pending = _busy_follow_up_codes(queues_next_turn=False)

    assert codes == [RejectCode.NOT_IDLE] * (MAX_PENDING_INPUTS + 1)
    assert pending == 0


def test_a_queued_turn_whose_claim_no_longer_holds_never_starts_and_closes_the_session() -> None:
    session = _QueueingSession()
    capture = StreamCapture()
    claims: list[bool] = [True, False]

    async def claim() -> bool:
        await asyncio.sleep(0)
        return claims.pop(0)

    live = LiveSessionController(
        LiveTask(7, 3, "coordinating", "claude_sdk", "m"), capture, claim, queues_next_turn=True
    )
    live.bind(session)

    async def run() -> ControlOutcome:
        queued = await live.follow_up("from another thread", command_id="other-thread", wait=1)
        capture.observe(result_message())
        budget = IdleWindowBudget(0.2, None, policy=idle_policy_for("coordinating", resident=True))
        await hold_idle_window(cast("HarnessSession", session), capture, live, capture.outcome(), budget=budget)
        return queued.outcome

    assert asyncio.run(run()) is ControlOutcome.ACCEPTED_NEXT_TURN
    assert session.prompts == []
    assert live.state == "closed"


def _hold_after_first_result(
    context_tokens: int, window: int, *, policy: IdlePolicy
) -> tuple[list[RejectCode | ControlOutcome], HarnessOutcome]:
    async def run() -> tuple[list[RejectCode | ControlOutcome], HarnessOutcome]:
        capture = StreamCapture()
        capture.observe(result_message(result="first", model_usage=_served_by(window)))
        capture.context_tokens = context_tokens
        session = _TurnSession(capture, window=window)
        live = _controller(capture)
        live.bind(session)
        held = asyncio.create_task(
            hold_idle_window(
                cast("HarnessSession", session),
                capture,
                live,
                capture.outcome(),
                budget=IdleWindowBudget(0.5, None, policy=policy),
            )
        )
        await asyncio.sleep(0.05)
        receipt = await live.follow_up("next", command_id="c0", wait=1)
        return [receipt.code or receipt.outcome], await held

    return asyncio.run(run())


@pytest.mark.parametrize(
    ("context_tokens", "rolls_over"),
    [(159_999, False), (160_000, True), (190_000, True)],
    ids=["one-under-the-bound", "at-the-bound", "well-past-the-bound"],
)
def test_the_resident_coordinator_hands_over_when_its_context_reaches_the_rollover_bound(
    context_tokens: int, *, rolls_over: bool
) -> None:
    verdicts, outcome = _hold_after_first_result(
        context_tokens, 200_000, policy=idle_policy_for("coordinating", resident=True)
    )

    assert outcome.rolled_over is rolls_over
    assert verdicts == [RejectCode.SESSION_CLOSED if rolls_over else ControlOutcome.ACCEPTED_NEW_TURN]


@pytest.mark.parametrize(
    "policy", [idle_policy_for("coordinating"), idle_policy_for("coding")], ids=["colleague", "work"]
)
def test_only_the_resident_coordinator_has_a_rollover_bound(policy: IdlePolicy) -> None:
    verdicts, outcome = _hold_after_first_result(190_000, 200_000, policy=policy)

    assert verdicts == [ControlOutcome.ACCEPTED_NEW_TURN]
    assert not outcome.rolled_over


class TestTheResidentRollover(TestCase):
    def test_the_resident_hands_over_at_eighty_percent_and_a_stored_row_does_not_move_it(self) -> None:
        ConfigSetting.objects.set_value("coordinator_rollover_fraction", 0.5)
        policy = idle_policy_for("coordinating", resident=True)
        assert not policy.rolls_over(159_999, 200_000)
        assert policy.rolls_over(160_000, 200_000)
        assert idle_policy_for("coordinating").rolls_over(199_999, 200_000) is False

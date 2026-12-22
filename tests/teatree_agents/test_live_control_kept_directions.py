"""A receipt confirms both the harness handoff and the durable direction."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from teatree.agents.live_control import ControlOutcome, LiveSessionController, LiveTask
from teatree.agents.runner_stream import StreamCapture


class Session:
    def __init__(self) -> None:
        self.received: list[str] = []

    async def steer(self, text: str, *, input_id: str, wait: float) -> None:
        self.received.append(text)

    async def follow_up(self, prompt: str) -> None:
        self.received.append(prompt)

    async def interrupt(self) -> None:
        pass


@pytest.mark.parametrize("kind", ["steer", "follow_up"])
def test_failed_settlement_never_confirms_or_repeats_a_handoff(kind: str) -> None:
    async def exercise() -> None:
        session = Session()
        controller = LiveSessionController(LiveTask(11, None, "coding", "h", "m"), StreamCapture())
        controller.bind(session)

        keep = AsyncMock(side_effect=OSError)
        controller.adopt_directions([], keep=keep, reserve=AsyncMock(return_value=None))
        send = controller.steer if kind == "steer" else controller.follow_up
        window = controller.begin_idle() if kind == "follow_up" else None
        first = asyncio.create_task(send("Continue", command_id="cmd", wait=1))
        if window is not None:
            turn = await asyncio.wait_for(window, 1)
            assert turn is not None
            await session.follow_up(turn.prompt)
            turn.started.set_result(None)
        receipt = await first
        assert receipt.outcome is ControlOutcome.UNKNOWN_DELIVERY
        assert await send("Continue", command_id="cmd", wait=1) == receipt
        assert len(session.received) == 1
        keep.assert_awaited_once_with(
            "Continue", "cmd", ControlOutcome.ACCEPTED_NEW_TURN if window else ControlOutcome.ACCEPTED_CURRENT_TURN
        )

    asyncio.run(exercise())


@pytest.mark.parametrize("kind", ["steer", "follow_up"])
def test_a_session_that_closes_while_reserving_receives_no_input(kind: str) -> None:
    async def exercise() -> None:
        session = Session()
        controller = LiveSessionController(
            LiveTask(11, None, "coding", "h", "m"), StreamCapture(), queues_next_turn=True
        )
        controller.bind(session)

        def close_before_delivery(text: str, command_id: str, kind: str, *, queued: bool) -> None:
            controller.close()

        keep = AsyncMock()
        controller.adopt_directions([], keep=keep, reserve=AsyncMock(side_effect=close_before_delivery))
        send = controller.steer if kind == "steer" else controller.follow_up
        receipt = await send("Continue", command_id="cmd", wait=1)
        assert receipt.outcome is ControlOutcome.REJECTED
        keep.assert_awaited_once_with("Continue", "cmd", ControlOutcome.REJECTED)
        assert session.received == []

    asyncio.run(exercise())


@pytest.mark.parametrize("kind", ["steer", "follow_up"])
def test_unconfirmed_reservation_never_reaches_a_turn(kind: str) -> None:
    async def exercise() -> None:
        controller = LiveSessionController(
            LiveTask(11, None, "coding", "h", "m"), StreamCapture(), queues_next_turn=True
        )
        session = Session()
        controller.bind(session)

        keep = AsyncMock()
        controller.adopt_directions([], keep=keep, reserve=AsyncMock(side_effect=OSError))
        send = controller.steer if kind == "steer" else controller.follow_up
        receipt = await send("Continue", command_id="cmd", wait=1)
        assert receipt.outcome is ControlOutcome.UNKNOWN_DELIVERY
        assert session.received == []
        assert controller.facts()["pending_inputs"] == 0
        keep.assert_not_awaited()

    asyncio.run(exercise())

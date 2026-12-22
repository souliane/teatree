"""An in-flight run checkpoints at its next heartbeat once a deploy drain closes admission.

The drain used to wait for every in-flight run to finish (up to its whole grace) and then
SIGKILL whatever was still going, recording no attempt and losing the conversation. The
heartbeat now reads the drain gate on every beat and interrupts the run so it parks with its
session id — deferring at most ``CHECKPOINT_MAX_DEFER_BEATS`` beats while a tool call is open.
"""

import asyncio
import contextlib
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import pytest
from claude_agent_sdk import AssistantMessage, ClaudeAgentOptions, SystemMessage, ToolUseBlock
from django.test import TestCase

import teatree.agents.runner as runner_mod
from teatree.agents import runner_heartbeat
from teatree.agents.compaction_guard import CompactionGuard, GuardedHarness
from teatree.agents.harness_options import HarnessOptions
from teatree.agents.live_control import ControlOutcome, ControlReceipt, LiveFence, LiveTask, RejectCode
from teatree.agents.live_idle import STANDARD_IDLE_POLICY, IdlePolicy
from teatree.agents.live_mailbox import shared_broker
from teatree.agents.live_registry import shared_registry
from teatree.agents.runner_heartbeat import (
    CHECKPOINT_GRACE_SECONDS,
    CHECKPOINT_MAX_DEFER_BEATS,
    HeartbeatRuntime,
    drain_reason_closing_connection,
    drive_with_heartbeat,
)
from teatree.agents.runner_stream import HarnessOutcome, StreamCapture, drain_turn
from teatree.agents.runner_watchdog import LoopWatchdog
from teatree.core.models import LeaseLostError, Task
from teatree.loop.drain import set_worker_quiescing
from teatree.mcp.agent_mailbox import MailboxClient
from tests.teatree_agents._sdk_fake import (
    FakeHarnessSession,
    InterruptibleSession,
    OneSessionHarness,
    assistant_text,
    result_message,
)

if TYPE_CHECKING:
    import psycopg2.extensions

_DRAIN = "this worker is quiescing for a rolling deploy"
_SESSION = "0f1e2d3c-4b5a-4968-8776-655443322110"
_TASK_PK = 7


_WATCHDOG = LoopWatchdog(max_runtime_seconds=5)


@dataclass(frozen=True, slots=True)
class _Ceilings:
    watchdog: LoopWatchdog = _WATCHDOG
    heartbeat_interval: float = 0.005
    idle_window_seconds: float = 0.0


_NO_BREACH = _Ceilings()


def _current_fence() -> LiveFence:
    facts = shared_registry().facts(_TASK_PK)
    assert facts is not None
    return LiveFence(facts["attempt"], facts["generation"])


def _drain_from_beat(first: int, calls: list[str]) -> Callable[[], str]:
    def drain_reason() -> str:
        calls.append("beat")
        return _DRAIN if len(calls) >= first else ""

    return drain_reason


def _no_lease_renewal(_task: Task) -> None:
    pass


def _lease_lost_on_beat(beat: int) -> Callable[[Task], None]:
    renewals: list[Task] = []

    def renew(task: Task) -> None:
        renewals.append(task)
        if len(renewals) >= beat:
            msg = f"lease lost for task {task.pk}: re-claimed by a competing worker"
            raise LeaseLostError(msg)

    return renew


def _drive(
    session: InterruptibleSession,
    *,
    drain_reason: Callable[[], str],
    renew_lease: Callable[[Task], None] = _no_lease_renewal,
    ceilings: _Ceilings = _NO_BREACH,
    task: Task | None = None,
) -> HarnessOutcome:
    runtime = HeartbeatRuntime(
        watchdog=ceilings.watchdog,
        heartbeat_interval=ceilings.heartbeat_interval,
        renew_lease=renew_lease,
        drain_reason=drain_reason,
        idle_policy=IdlePolicy(window_seconds=ceilings.idle_window_seconds),
    )
    return asyncio.run(
        drive_with_heartbeat(
            task or Task(phase="coding"), "p", ClaudeAgentOptions(), OneSessionHarness(session), runtime=runtime
        )
    )


class _TwoTurnSession(InterruptibleSession):
    def __init__(self) -> None:
        super().__init__([], session_id=_SESSION)
        self.prompts: list[str] = []

    async def follow_up(self, prompt: str) -> None:
        self.prompts.append(prompt)

    async def receive_response(self) -> AsyncIterator[Any]:
        text = "second" if self.prompts else "first"
        yield assistant_text(text)
        yield result_message(session_id=_SESSION, result=text)


def test_drain_turn_keeps_the_first_turn_text_and_uses_the_latest_result() -> None:
    capture = StreamCapture()
    capture.observe(assistant_text("first"))
    capture.observe(result_message(result="first"))
    session = FakeHarnessSession([assistant_text("second"), result_message(result="second")])

    outcome = asyncio.run(drain_turn(session, capture))

    assert outcome.agent_text == "first\nsecond"
    assert outcome.result_message is not None
    assert outcome.result_message.result == "second"


def test_an_idle_follow_up_keeps_the_claim_and_records_the_second_turn() -> None:
    session = _TwoTurnSession()
    renewals: list[int] = []

    def renew(_task: Task) -> None:
        renewals.append(1)

    with ThreadPoolExecutor(1) as worker:
        driven = worker.submit(
            _drive,
            session,
            drain_reason=lambda: "",
            renew_lease=renew,
            task=Task(pk=_TASK_PK, phase="coding"),
            ceilings=_Ceilings(idle_window_seconds=0.2),
        )
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and not any(row["state"] == "idle" for row in shared_registry().sessions()):
            if driven.done():
                driven.result()
                break
            time.sleep(0.005)
        assert any(row["state"] == "idle" for row in shared_registry().sessions())
        receipt = asyncio.run(
            shared_registry().follow_up(_TASK_PK, "continue", command_id="next", wait=0.1, fence=_current_fence())
        )
        outcome = driven.result(timeout=3)

    assert receipt.outcome is ControlOutcome.ACCEPTED_NEW_TURN
    assert len(session.prompts) == 1
    assert outcome.agent_text == "first\nsecond"
    assert len(renewals) > 1


def test_each_drive_gets_a_fresh_live_attempt_under_one_task_claim() -> None:
    task = Task(pk=_TASK_PK, phase="coding", claimed_at=datetime.now(UTC), claimed_generation="worker-one")
    attempts: list[str] = []

    for _ in range(2):
        read = threading.Event()
        with ThreadPoolExecutor(1) as worker:
            driven = worker.submit(
                _drive,
                _TwoTurnSession(),
                # The session stays idle until its facts were read, however late this thread gets to it.
                drain_reason=lambda read=read: _DRAIN if read.is_set() else "",
                task=task,
                ceilings=_Ceilings(idle_window_seconds=5),
            )
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline and not any(
                row["state"] == "idle" for row in shared_registry().sessions()
            ):
                time.sleep(0.005)
            facts = shared_registry().facts(_TASK_PK)
            read.set()
            assert facts is not None
            assert facts["state"] == "idle"
            assert facts["generation"] == "worker-one"
            attempts.append(facts["attempt"])
            driven.result(timeout=2)

    assert attempts[0] != attempts[1]


def test_a_wedged_follow_up_obeys_the_original_runtime_deadline() -> None:
    released = asyncio.Event()

    class WedgedSecondTurn(_TwoTurnSession):
        loop: asyncio.AbstractEventLoop | None = None

        async def receive_response(self) -> AsyncIterator[Any]:
            if self.prompts:
                self.loop = asyncio.get_running_loop()
                await released.wait()
            yield result_message(session_id=_SESSION, result="done")

    session = WedgedSecondTurn()
    ceiling = _Ceilings(
        watchdog=LoopWatchdog(max_runtime_seconds=1),
        idle_window_seconds=2,
    )

    with ThreadPoolExecutor(1) as worker:
        driven = worker.submit(
            _drive,
            session,
            drain_reason=lambda: "",
            task=Task(pk=_TASK_PK, phase="coding"),
            ceilings=ceiling,
        )
        try:
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline and not any(
                row["state"] == "idle" for row in shared_registry().sessions()
            ):
                time.sleep(0.005)
            assert any(row["state"] == "idle" for row in shared_registry().sessions())
            receipt = asyncio.run(
                shared_registry().follow_up(_TASK_PK, "continue", command_id="wedged", wait=0.1, fence=_current_fence())
            )
            outcome = driven.result(timeout=3)
        finally:
            if session.loop is not None and not session.loop.is_closed():
                session.loop.call_soon_threadsafe(released.set)

    assert receipt.outcome is ControlOutcome.ACCEPTED_NEW_TURN
    assert outcome.stuck_reason is not None
    assert len(session.prompts) == 1
    assert "continue" in session.prompts[0]


def test_the_idle_window_stops_after_the_follow_up_turn_cap() -> None:
    session = _TwoTurnSession()

    with ThreadPoolExecutor(1) as worker:
        driven = worker.submit(
            _drive,
            session,
            drain_reason=lambda: "",
            task=Task(pk=_TASK_PK, phase="coding"),
            ceilings=_Ceilings(idle_window_seconds=2),
        )
        receipts = []
        fence: LiveFence | None = None
        for index in range(STANDARD_IDLE_POLICY.max_turns or 0):
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline and not any(
                row["state"] == "idle" for row in shared_registry().sessions()
            ):
                if driven.done():
                    driven.result()
                time.sleep(0.005)
            assert any(row["state"] == "idle" for row in shared_registry().sessions())
            fence = _current_fence()
            receipts.append(
                asyncio.run(
                    shared_registry().follow_up(_TASK_PK, "continue", command_id=str(index), wait=0.1, fence=fence)
                )
            )
        facts = None
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            facts = shared_registry().facts(_TASK_PK)
            if facts is None or facts["state"] != "busy":
                break
            time.sleep(0.005)
        assert facts is None or facts["state"] != "busy"
        assert fence is not None
        fifth = asyncio.run(
            shared_registry().follow_up(_TASK_PK, "fifth", command_id="past-cap", wait=0.1, fence=fence)
        )
        assert (fifth.outcome, fifth.code) == (ControlOutcome.REJECTED, RejectCode.SESSION_CLOSED)
        assert len(session.prompts) == 4
        driven.result(timeout=3)

    past_cap = [
        asyncio.run(shared_registry().follow_up(_TASK_PK, "once more", command_id="later", wait=0.1, fence=fence)),
        asyncio.run(shared_registry().push(_TASK_PK, "peer note", command_id="peer-past-cap", wait=0.1, fence=fence)),
    ]
    assert all(receipt.outcome is ControlOutcome.ACCEPTED_NEW_TURN for receipt in receipts), receipts
    assert len(session.prompts) == 4
    assert [(late.outcome, late.code) for late in past_cap] == [
        (ControlOutcome.REJECTED, RejectCode.SESSION_CLOSED)
    ] * 2
    assert not shared_registry().sessions()


def test_a_drain_during_idle_records_success_without_checkpointing() -> None:
    session = _TwoTurnSession()
    started = time.monotonic()

    outcome = _drive(
        session,
        drain_reason=lambda: _DRAIN,
        ceilings=_Ceilings(idle_window_seconds=1),
    )

    assert time.monotonic() - started < 0.5
    assert outcome.stuck_reason is None
    assert outcome.checkpointed is False
    assert outcome.agent_text == "first"
    assert session.prompts == []
    assert session.interrupts == 0


def test_the_runtime_ceiling_does_not_interrupt_a_finished_idle_turn() -> None:
    class RuntimeProbe(LoopWatchdog):
        def breach_reason(self, *, elapsed_seconds: float) -> str | None:
            return "runtime ceiling would fire" if elapsed_seconds > 0.03 else None

    session = _TwoTurnSession()
    short_runtime = RuntimeProbe(max_runtime_seconds=3600)

    outcome = _drive(
        session,
        drain_reason=lambda: "",
        ceilings=_Ceilings(watchdog=short_runtime, idle_window_seconds=0.1),
    )

    assert outcome.stuck_reason is None
    assert outcome.checkpointed is False
    assert session.interrupts == 0


def test_a_lost_lease_during_idle_remains_a_lost_lease() -> None:
    session = _TwoTurnSession()

    outcome = _drive(
        session,
        drain_reason=lambda: "",
        renew_lease=_lease_lost_on_beat(1),
        ceilings=_Ceilings(idle_window_seconds=0.1),
    )

    assert outcome.lease_lost is True
    assert outcome.checkpointed is False
    assert session.interrupts == 0


def test_the_idle_window_is_shorter_than_the_drain_grace() -> None:
    assert 0 < (STANDARD_IDLE_POLICY.window_seconds or 0) < CHECKPOINT_GRACE_SECONDS


def _open_tool_call() -> AssistantMessage:
    return AssistantMessage(content=[ToolUseBlock(id="t1", name="Bash", input={})], model="m")


def test_a_drain_interrupts_the_run_at_its_next_heartbeat() -> None:
    session = InterruptibleSession([], session_id=_SESSION)

    outcome = _drive(session, drain_reason=_drain_from_beat(2, []))

    assert outcome.checkpointed is True
    assert outcome.stuck_reason == f"checkpoint: {_DRAIN}"
    assert session.interrupts == 1
    assert outcome.result_message is not None
    assert outcome.result_message.session_id == _SESSION


def test_no_drain_never_interrupts_the_run() -> None:
    session = InterruptibleSession([], session_id=_SESSION)
    calls: list[str] = []

    outcome = _drive(session, drain_reason=_drain_from_beat(10**9, calls), renew_lease=_lease_lost_on_beat(3))

    assert len(calls) == 2, "the heartbeat must read the gate on every beat it survives"
    assert outcome.checkpointed is False
    assert outcome.lease_lost is True


def test_an_open_tool_call_defers_the_checkpoint_to_the_beat_cap() -> None:
    session = InterruptibleSession([_open_tool_call()], session_id=_SESSION)
    calls: list[str] = []

    outcome = _drive(session, drain_reason=_drain_from_beat(1, calls))

    assert outcome.checkpointed is True
    assert session.interrupts == 1
    assert len(calls) == CHECKPOINT_MAX_DEFER_BEATS + 1


def test_a_lost_lease_is_still_a_lost_lease_not_a_checkpoint() -> None:
    session = InterruptibleSession([], session_id=_SESSION)

    outcome = _drive(session, drain_reason=_drain_from_beat(1, []), renew_lease=_lease_lost_on_beat(1))

    assert outcome.lease_lost is True
    assert outcome.checkpointed is False
    assert session.interrupts == 1


def test_an_unreadable_gate_keeps_the_run_going() -> None:
    def unreadable() -> str:
        msg = "deadlock detected"
        raise RuntimeError(msg)

    session = InterruptibleSession([], session_id=_SESSION)

    with patch.object(runner_heartbeat, "logger") as logger:
        outcome = _drive(session, drain_reason=unreadable, renew_lease=_lease_lost_on_beat(3))

    assert outcome.checkpointed is False
    assert outcome.lease_lost is True, "the run kept going past both unreadable beats"
    assert logger.warning.call_count >= 2


class _SlowToStopSession(InterruptibleSession):
    """A session whose interrupt lands late: it works on until released, or until its Nth interrupt."""

    def __init__(self, *, stops_on_interrupt: int = 0) -> None:
        super().__init__([], session_id=_SESSION)
        self._stops_on_interrupt = stops_on_interrupt
        self._released = asyncio.Event()
        self._loop: asyncio.AbstractEventLoop | None = None

    async def receive_response(self) -> AsyncIterator[Any]:
        self._loop = asyncio.get_running_loop()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._released.wait(), timeout=2)
        yield result_message(session_id=_SESSION, subtype="error_during_execution", is_error=True)

    async def interrupt(self) -> None:
        self.interrupts += 1
        if self.interrupts == self._stops_on_interrupt:
            self._released.set()

    def release_from_another_thread(self) -> None:
        if self._loop is not None:
            self._loop.call_soon_threadsafe(self._released.set)


def test_the_beat_keeps_the_lease_alive_until_an_interrupted_run_ends() -> None:
    session = _SlowToStopSession()
    renewals_after_the_interrupt: list[int] = []

    def renew(_task: Task) -> None:
        if session.interrupts:
            renewals_after_the_interrupt.append(session.interrupts)
            if len(renewals_after_the_interrupt) == 2:
                session.release_from_another_thread()

    outcome = _drive(session, drain_reason=_drain_from_beat(1, []), renew_lease=renew)

    assert len(renewals_after_the_interrupt) >= 2, "an interrupted run still holds its claim until it ends"
    assert session.interrupts == 1, "one interrupt request, not one per beat"
    assert outcome.checkpointed is True


def test_a_lease_lost_after_the_checkpoint_request_stops_the_beat_and_stays_a_checkpoint() -> None:
    session = _SlowToStopSession(stops_on_interrupt=2)

    outcome = _drive(session, drain_reason=_drain_from_beat(1, []), renew_lease=_lease_lost_on_beat(2))

    assert session.interrupts == 2, "the run is asked to stop again once a rival holds its claim"
    assert outcome.checkpointed is True
    assert outcome.lease_lost is False, "the flags name what first interrupted the run"
    assert outcome.stuck_reason == f"checkpoint: {_DRAIN}"


def test_cancel_keeps_interrupting_until_the_drive_returns() -> None:
    session = _SlowToStopSession(stops_on_interrupt=3)
    with patch.object(runner_heartbeat._Heartbeat, "_cancelled", return_value=True, create=True):
        _drive(session, drain_reason=lambda: "", renew_lease=_lease_lost_on_beat(1))

    assert session.interrupts == 3


class _OperatorSteerableSession(InterruptibleSession):
    """Takes operator input, and lets one land from another thread the moment the run is told to stop."""

    def __init__(self) -> None:
        super().__init__([], session_id=_SESSION)
        self.steered: list[str] = []
        self.receipts: list[ControlReceipt] = []

    async def steer(self, text: str, *, input_id: str, wait: float) -> None:
        del text, wait
        self.steered.append(input_id)

    def operator_steer(self, command_id: str) -> None:
        facts = shared_registry().facts(_TASK_PK)
        assert facts is not None
        steer = shared_registry().steer(
            _TASK_PK,
            "stop and report",
            command_id=command_id,
            wait=0.05,
            fence=LiveFence(facts["attempt"], facts["generation"]),
        )
        self.receipts.append(asyncio.run(steer))

    async def interrupt(self) -> None:
        await asyncio.to_thread(self.operator_steer, "after-interrupt")
        await super().interrupt()


def test_one_drive_publishes_one_fence_to_the_registry_and_the_mailbox() -> None:
    class _PeerSession(InterruptibleSession):
        def __init__(self) -> None:
            super().__init__([], session_id=_SESSION)
            self.received = asyncio.Event()

        async def receive_response(self) -> AsyncIterator[object]:
            await self.received.wait()
            yield result_message(session_id=_SESSION)

        async def steer(self, text: str, *, input_id: str, wait: float) -> None:
            self.received.set()

    session = _PeerSession()
    task = Task(pk=_TASK_PK, ticket_id=3, phase="coding")
    harness = GuardedHarness(OneSessionHarness(session), CompactionGuard(), "pydantic_ai")
    runtime = HeartbeatRuntime(
        watchdog=_NO_BREACH.watchdog,
        heartbeat_interval=_NO_BREACH.heartbeat_interval,
        renew_lease=_no_lease_renewal,
        drain_reason=lambda: "",
    )

    def drive_peer() -> HarnessOutcome:
        return asyncio.run(drive_with_heartbeat(task, "p", ClaudeAgentOptions(), harness, runtime=runtime))

    with ThreadPoolExecutor(max_workers=1) as pool:
        drive = pool.submit(drive_peer)
        broker = shared_broker()
        deadline = time.monotonic() + 5
        while not (facts := shared_registry().facts(_TASK_PK)) or not broker.identities():
            assert time.monotonic() < deadline
            time.sleep(0.01)
        [peer] = broker.identities()
        participant = broker._by_address[peer["address"]]
        assert participant.task.fence == LiveFence(facts["attempt"], facts["generation"])
        sender = broker.register(room="3", harness="claude_sdk", label="sender")
        receipt = asyncio.run(
            MailboxClient(sender.socket_path, sender.token).send(peer["address"], "hello", "one", timeout_seconds=1)
        )
        assert (receipt["outcome"], receipt["queued_in_inbox"]) == ("accepted_current_turn", False)
        assert drive.result(timeout=5).result_message is not None


@pytest.mark.parametrize(
    ("drain_reason", "renew_lease", "ceilings", "stopped_by"),
    [
        pytest.param(_drain_from_beat(1, []), _no_lease_renewal, _NO_BREACH, "checkpoint:", id="checkpoint"),
        pytest.param(
            _drain_from_beat(10**9, []), _lease_lost_on_beat(1), _NO_BREACH, "lease lost for task", id="lost-lease"
        ),
        pytest.param(
            _drain_from_beat(10**9, []),
            _no_lease_renewal,
            _Ceilings(watchdog=replace(_WATCHDOG, max_runtime_seconds=0.05), heartbeat_interval=60),
            "runtime ceiling exceeded",
            id="runtime-ceiling",
        ),
    ],
)
def test_a_steer_that_lands_as_the_run_is_told_to_stop_is_refused_not_delivered(
    drain_reason: Callable[[], str], renew_lease: Callable[[Task], None], ceilings: _Ceilings, stopped_by: str
) -> None:
    session = _OperatorSteerableSession()

    outcome = _drive(
        session,
        drain_reason=drain_reason,
        renew_lease=renew_lease,
        ceilings=ceilings,
        task=Task(pk=_TASK_PK, phase="coding"),
    )

    assert (outcome.stuck_reason or "").startswith(stopped_by)
    assert session.interrupts == 1
    assert [(r.outcome, r.code) for r in session.receipts] == [(ControlOutcome.REJECTED, RejectCode.SESSION_CLOSED)]
    assert session.steered == []


def test_a_steer_taken_before_a_drain_checkpoint_stays_delivered_and_the_run_is_interrupted_once() -> None:
    session = _OperatorSteerableSession()

    def steer_on_the_first_beat(_task: Task) -> None:
        if not session.receipts:
            session.operator_steer("before-drain")

    outcome = _drive(
        session,
        drain_reason=_drain_from_beat(3, []),
        renew_lease=steer_on_the_first_beat,
        task=Task(pk=_TASK_PK, phase="coding"),
    )

    assert session.receipts[0].outcome is ControlOutcome.ACCEPTED_CURRENT_TURN
    assert session.steered == ["before-drain"]
    assert session.interrupts == 1
    assert outcome.checkpointed is True


class _CompactingSession(_OperatorSteerableSession):
    """Takes operator input, then reports the CLI compacting; it ends only once the directions are restated."""

    def __init__(self, restatement_timeout: float = 5, boundary_delay: float = 0) -> None:
        super().__init__()
        self.texts: list[str] = []
        self._taken = asyncio.Event()
        self._restated = asyncio.Event()
        self.restatement_timeout = restatement_timeout
        self.boundary_delay = boundary_delay

    async def steer(self, text: str, *, input_id: str, wait: float) -> None:
        await super().steer(text, input_id=input_id, wait=wait)
        self.texts.append(text)
        (self._restated if input_id.startswith("compact:") else self._taken).set()

    async def receive_response(self) -> AsyncIterator[Any]:
        await self._taken.wait()
        await asyncio.sleep(self.boundary_delay)
        yield SystemMessage(subtype="compact_boundary", data={})
        await asyncio.wait_for(self._restated.wait(), timeout=self.restatement_timeout)
        yield result_message(session_id=_SESSION)


def test_a_compaction_mid_run_restates_the_accepted_direction_into_the_same_turn() -> None:
    session = _CompactingSession()

    def steer_once(_task: Task) -> None:
        if not session.steered:
            session.operator_steer("c-1")

    outcome = _drive(session, drain_reason=lambda: "", renew_lease=steer_once, task=Task(pk=_TASK_PK, phase="coding"))

    [direction, restated] = session.steered
    assert direction == "c-1"
    assert restated.startswith("compact:")
    assert "stop and report" in session.texts[1]
    assert outcome.result_message is not None


def test_a_compaction_restates_before_the_next_stream_frame_without_a_heartbeat() -> None:
    session = _CompactingSession(restatement_timeout=0.01, boundary_delay=0.05)

    def steer_once(_task: Task) -> None:
        if not session.steered:
            session.operator_steer("c-1")

    outcome = _drive(
        session,
        drain_reason=lambda: "",
        renew_lease=steer_once,
        ceilings=_Ceilings(heartbeat_interval=0.1),
        task=Task(pk=_TASK_PK, phase="coding"),
    )

    assert outcome.result_message is not None
    assert len(session.steered) == 2
    assert session.steered[1].startswith("compact:")


def test_the_runner_wires_the_gate_read_off_the_event_loop_into_every_run() -> None:
    # An ORM read on the event-loop thread is refused by Django, and the config tier then answers "open".
    read_on: list[threading.Thread] = []

    def gate() -> str:
        read_on.append(threading.current_thread())
        return _DRAIN

    task = Task(phase="coding")
    session = InterruptibleSession([], session_id=_SESSION)
    watchdog = LoopWatchdog(max_runtime_seconds=5)

    with (
        patch.object(runner_mod, "_HEARTBEAT_INTERVAL", 0.005),
        patch.object(Task, "renew_lease"),
        patch.object(runner_heartbeat, "drain_block_reason", gate),
    ):
        outcome = asyncio.run(
            runner_mod._drive_with_heartbeat(
                task, "p", ClaudeAgentOptions(), OneSessionHarness(session), watchdog=watchdog
            )
        )

    assert outcome.checkpointed is True
    assert outcome.stuck_reason == f"checkpoint: {_DRAIN}"
    assert read_on[0] is not threading.main_thread()


class TestTheProductionDrainRead(TestCase):
    def test_it_reports_the_quiescing_gate(self) -> None:
        set_worker_quiescing(value=True)

        assert drain_reason_closing_connection() == _DRAIN

    def test_it_closes_its_worker_threads_raw_handle(self) -> None:
        raws: list[psycopg2.extensions.connection] = []

        def _touch_the_orm() -> str:
            from django.db import connection

            connection.ensure_connection()
            raws.append(connection.connection)
            return ""

        with patch.object(runner_heartbeat, "drain_block_reason", _touch_the_orm), ThreadPoolExecutor(1) as worker:
            worker.submit(drain_reason_closing_connection).result()

        assert raws, "the drain read never opened the worker thread's connection"
        assert raws[0].closed


def test_one_pydantic_drive_publishes_one_fence_to_the_registry_and_the_mailbox() -> None:
    mailbox_tasks: list[LiveTask] = []
    registry_tasks: list[LiveTask] = []
    registry = shared_registry()
    real_bound, real_attach = runner_heartbeat.bound_task_mailbox, registry.attach

    @contextlib.contextmanager
    def bound_spy(options: ClaudeAgentOptions, live_task: LiveTask) -> Any:
        mailbox_tasks.append(live_task)
        with real_bound(options, live_task) as identity:
            assert identity is not None
            peer = shared_broker().identity_of(identity.address)
            assert peer is not None
            assert peer["can_receive"] is True
            assert HarnessOptions.from_sdk_options(options).mailbox is not None
            yield identity

    def attach_spy(
        live_task: LiveTask,
        capture: Any,
        *,
        claim_live: Callable[[], Awaitable[bool]] | None = None,
        queues_next_turn: bool = False,
    ) -> Any:
        registry_tasks.append(live_task)
        return real_attach(live_task, capture, claim_live=claim_live, queues_next_turn=queues_next_turn)

    runtime = HeartbeatRuntime(
        watchdog=_WATCHDOG,
        heartbeat_interval=0.005,
        renew_lease=_no_lease_renewal,
        drain_reason=_drain_from_beat(1, []),
    )
    harness = GuardedHarness(
        harness=OneSessionHarness(InterruptibleSession([], session_id=_SESSION)),
        guard=CompactionGuard(),
        name="pydantic_ai",
    )
    with (
        patch.object(runner_heartbeat, "bound_task_mailbox", bound_spy),
        patch.object(registry, "attach", attach_spy),
    ):
        asyncio.run(
            drive_with_heartbeat(Task(pk=_TASK_PK, phase="coding"), "p", ClaudeAgentOptions(), harness, runtime=runtime)
        )

    assert len(mailbox_tasks) == len(registry_tasks) == 1
    assert mailbox_tasks[0].harness == registry_tasks[0].harness == "pydantic_ai"
    assert mailbox_tasks[0].fence == registry_tasks[0].fence


def _sessions_stored_by(harness_name: str) -> list[tuple[str, str]]:
    stored: list[tuple[str, str]] = []
    session = InterruptibleSession([SystemMessage(subtype="init", data={"session_id": _SESSION})], session_id=_SESSION)
    runtime = HeartbeatRuntime(
        watchdog=_WATCHDOG,
        heartbeat_interval=0.005,
        renew_lease=_no_lease_renewal,
        drain_reason=_drain_from_beat(4, []),
        store_session=lambda task, session_id: stored.append((task.phase, session_id)) is None,
    )
    harness = GuardedHarness(harness=OneSessionHarness(session), guard=CompactionGuard(), name=harness_name)

    with patch("teatree.core.overlay_loader.get_all_overlays", return_value={}):  # core behaviour, no overlay hooks
        asyncio.run(drive_with_heartbeat(Task(phase="coding"), "p", ClaudeAgentOptions(), harness, runtime=runtime))
    return stored


def test_the_run_stores_its_session_once_at_the_first_beat_after_the_harness_named_it() -> None:
    assert _sessions_stored_by("claude_sdk") == [("coding", _SESSION)]


@pytest.mark.parametrize("harness_name", ["claude_vertex", "pydantic_ai"])
def test_a_run_on_another_harness_never_points_the_claude_session_row_at_its_conversation(harness_name: str) -> None:
    assert _sessions_stored_by(harness_name) == []


def test_an_unreadable_drain_during_idle_does_not_invent_a_drain_or_checkpoint(
    caplog: pytest.LogCaptureFixture,
) -> None:
    def unreadable() -> str:
        message = "drain state unavailable"
        raise OSError(message)

    session = _TwoTurnSession()
    outcome = _drive(session, drain_reason=unreadable, ceilings=_Ceilings(idle_window_seconds=0.1))

    assert outcome.stuck_reason is None
    assert outcome.checkpointed is False
    assert outcome.agent_text == "first"
    assert session.interrupts == 0
    assert "the idle window continues" in caplog.text

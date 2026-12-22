import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from time import monotonic

from claude_agent_sdk import ResultMessage

from teatree.agents.claude_sdk_session import ClaudeSdkSession, LiveInputQueue
from teatree.agents.live_client import LiveClient
from teatree.agents.live_control import LiveSessionController
from teatree.agents.live_idle import IdleWindowBudget, hold_idle_window
from teatree.agents.live_mailbox import LiveMailboxBroker
from teatree.agents.live_registry import shared_registry
from teatree.agents.runner_stream import HarnessOutcome, StreamCapture, drain_turn
from tests.teatree_live_control.live_scripted_worker import scripted_task
from tests.teatree_live_control.live_worker_kit import WAIT_SECONDS, LiveCliRun, run_live, until

FIRST_PROMPT = "do the task"
SHORT_WINDOW_SECONDS = 0.8
LONG_WINDOW_SECONDS = 60.0
STEER_WAIT_SECONDS = 8
REJECTED_EXIT = 3
OFFLINE_EXIT = 5


class ScriptedHarnessClient:
    def __init__(self, *, hold_first_turn: bool) -> None:
        self.queries: list[str] = []
        self.interrupts = 0
        self._first_turn_may_end = asyncio.Event()
        if not hold_first_turn:
            self._first_turn_may_end.set()

    def end_first_turn(self) -> None:
        self._first_turn_may_end.set()

    async def query(self, prompt: str) -> None:
        self.queries.append(prompt)

    async def receive_response(self) -> AsyncIterator[ResultMessage]:
        if len(self.queries) == 1:
            await self._first_turn_may_end.wait()
        yield ResultMessage(
            subtype="success", duration_ms=10, duration_api_ms=8, is_error=False, num_turns=1, session_id=""
        )

    async def interrupt(self) -> None:
        self.interrupts += 1


@dataclass(frozen=True)
class ClaudeScene:
    harness: ScriptedHarnessClient
    session: ClaudeSdkSession
    capture: StreamCapture
    live: LiveSessionController

    def drain_first_turn(self) -> asyncio.Task[HarnessOutcome]:
        return asyncio.create_task(drain_turn(self.session, self.capture))

    def hold_idle_window(self, outcome: HarnessOutcome, seconds: float) -> asyncio.Task[HarnessOutcome]:
        budget = IdleWindowBudget(seconds, None)
        return asyncio.create_task(hold_idle_window(self.session, self.capture, self.live, outcome, budget=budget))


@asynccontextmanager
async def attached_claude_session(task_pk: int, *, hold_first_turn: bool) -> AsyncIterator[ClaudeScene]:
    harness = ScriptedHarnessClient(hold_first_turn=hold_first_turn)
    session = ClaudeSdkSession(harness, LiveInputQueue())
    capture = StreamCapture()
    async with shared_registry().attach(scripted_task(task_pk), capture) as live:
        live.bind(session)
        await session.query(FIRST_PROMPT)
        yield ClaudeScene(harness, session, capture, live)


def _outcome_of(run: LiveCliRun) -> tuple[int, object, object]:
    return run.exit_code, run.receipt["outcome"], run.receipt["code"]


async def _follow_up_inside_then_after_the_window_expired(
    task_pk: int, client: LiveClient
) -> tuple[dict[str, object], LiveCliRun, ScriptedHarnessClient]:
    async with attached_claude_session(task_pk, hold_first_turn=False) as claude:
        held = claude.hold_idle_window(await claude.drain_first_turn(), SHORT_WINDOW_SECONDS)
        await until(lambda: claude.live.idle, "the idle window to open")
        inside = await asyncio.to_thread(client.follow_up, task_pk, "inside the window", command_id="fu-inside", wait=5)
        async with asyncio.timeout(WAIT_SECONDS):
            await held
        after = await asyncio.to_thread(
            run_live, "follow-up", str(task_pk), "--text", "after the window", "--command-id", "fu-after", "--wait", "5"
        )
    return dict(inside), after, claude.harness


def test_a_follow_up_racing_the_idle_window_expiry_never_starts_a_turn(
    live_dir: Path, task_list_without_database: None
) -> None:
    task_pk = 4701
    with LiveMailboxBroker(runtime_dir=live_dir):
        inside, after, harness = asyncio.run(
            _follow_up_inside_then_after_the_window_expired(task_pk, LiveClient(live_dir=live_dir))
        )

    assert (inside["outcome"], inside["code"]) == ("accepted_new_turn", None)
    assert after.exit_code == OFFLINE_EXIT
    assert "offline: session_closed" in after.stderr
    assert len(harness.queries) == 2
    assert "inside the window" in harness.queries[1]
    assert not any("after the window" in prompt for prompt in harness.queries)


async def _steer_while_the_turn_ends_then_steer_after(task_pk: int) -> tuple[LiveCliRun, float, LiveCliRun, list[str]]:
    async with attached_claude_session(task_pk, hold_first_turn=True) as claude:
        first_turn = claude.drain_first_turn()
        started = monotonic()
        racing = asyncio.create_task(
            asyncio.to_thread(
                run_live,
                "steer",
                str(task_pk),
                "--text",
                "racing the turn end",
                "--command-id",
                "steer-racing",
                "--wait",
                str(STEER_WAIT_SECONDS),
            )
        )
        await until(lambda: claude.live.facts()["pending_inputs"] == 1, "the steer to wait for a safe boundary")
        claude.harness.end_first_turn()
        held = claude.hold_idle_window(await first_turn, LONG_WINDOW_SECONDS)
        raced = await racing
        raced_after = monotonic() - started
        await until(lambda: claude.live.idle, "the idle window to open")
        late = await asyncio.to_thread(
            run_live,
            "steer",
            str(task_pk),
            "--text",
            "after the turn end",
            "--command-id",
            "steer-late",
            "--wait",
            str(STEER_WAIT_SECONDS),
        )
        claude.live.close()
        await held
    return raced, raced_after, late, claude.harness.queries


def test_a_steer_racing_the_turn_end_is_turn_ended_and_never_starts_a_turn(live_dir: Path) -> None:
    with LiveMailboxBroker(runtime_dir=live_dir):
        raced, raced_after, late, queries = asyncio.run(_steer_while_the_turn_ends_then_steer_after(4702))

    assert _outcome_of(raced) == (REJECTED_EXIT, "rejected", "turn_ended")
    assert raced_after < STEER_WAIT_SECONDS / 2
    assert _outcome_of(late) == (REJECTED_EXIT, "rejected", "turn_ended")
    assert queries == [FIRST_PROMPT]


async def _pause_once_the_turn_has_ended(task_pk: int) -> tuple[LiveCliRun, int]:
    async with attached_claude_session(task_pk, hold_first_turn=False) as claude:
        held = claude.hold_idle_window(await claude.drain_first_turn(), LONG_WINDOW_SECONDS)
        await until(lambda: claude.live.idle, "the idle window to open")
        pause = await asyncio.to_thread(run_live, "pause", str(task_pk), "--command-id", "pause-late")
        claude.live.close()
        await held
    return pause, claude.harness.interrupts


def test_a_pause_racing_the_turn_end_is_turn_ended_and_interrupts_nothing(live_dir: Path) -> None:
    with LiveMailboxBroker(runtime_dir=live_dir):
        pause, interrupts = asyncio.run(_pause_once_the_turn_has_ended(4703))

    assert _outcome_of(pause) == (REJECTED_EXIT, "rejected", "turn_ended")
    assert interrupts == 0

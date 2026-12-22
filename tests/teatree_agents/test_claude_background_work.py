"""A session is held open for the background sub-agents it started, and an admin is told when it cannot be."""

import asyncio
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING, Any, cast

import pytest
from claude_agent_sdk import ClaudeAgentOptions
from claude_agent_sdk.types import HookContext, HookMatcher, StopHookInput, SubagentStopHookInput

from teatree.agents import claude_background_work
from teatree.agents.claude_background_work import BackgroundWork, announce_lost_background_work
from teatree.agents.live_control import UNASKED_TURN, ControlOutcome, LiveSessionController, LiveTask
from teatree.agents.live_idle import IdleWindowBudget, hold_idle_window
from teatree.agents.runner_heartbeat import _opens_idle_window
from teatree.agents.runner_stream import HarnessOutcome, StreamCapture
from teatree.core.modelkit.notify_policy import NotifyAudience
from tests.teatree_agents._sdk_fake import assistant_text, result_message

if TYPE_CHECKING:
    from teatree.agents.harness import HarnessSession

_CONTEXT = cast("HookContext", {"signal": None})
_REVIEW = {"id": "a1", "type": "subagent", "status": "running", "description": "Full architectural review"}


def _turn_ended(work: BackgroundWork, *in_flight: dict[str, str]) -> None:
    asyncio.run(_turn_ends(work, *in_flight))


async def _turn_ends(work: BackgroundWork, *in_flight: dict[str, str]) -> None:
    await work.on_stop(cast("StopHookInput", {"background_tasks": list(in_flight)}), None, _CONTEXT)


async def _stops(work: BackgroundWork, agent_id: str) -> None:
    await work.on_subagent_stop(cast("SubagentStopHookInput", {"agent_id": agent_id}), None, _CONTEXT)


class TestWhatASessionHolds:
    def test_a_running_sub_agent_listed_at_the_end_of_a_turn_is_held(self) -> None:
        work = BackgroundWork()
        _turn_ended(work, _REVIEW)

        assert work.running == ("Full architectural review",)

    def test_a_shell_command_or_a_monitor_in_the_background_is_not_a_sub_agent(self) -> None:
        work = BackgroundWork()
        _turn_ended(work, {"id": "s1", "type": "shell", "status": "running", "description": "dev server"})

        assert work.running == ()

    def test_whether_a_shell_command_runs_is_known_until_a_turn_ends_without_one(self) -> None:
        work = BackgroundWork()
        _turn_ended(work, {"id": "s1", "type": "shell", "status": "running", "description": "the test run"})
        ran = work.command_runs
        _turn_ended(work, _REVIEW)

        assert (ran, work.command_runs) == (True, False)

    def test_a_later_turn_end_replaces_the_list_with_what_the_harness_reports(self) -> None:
        work = BackgroundWork()
        _turn_ended(work, _REVIEW)
        _turn_ended(work)

        assert work.running == ()

    def test_a_turn_end_that_lists_nothing_at_all_leaves_the_list_alone(self) -> None:
        work = BackgroundWork()

        async def run() -> None:
            await _turn_ends(work, _REVIEW)
            await work.on_stop(cast("StopHookInput", {}), None, _CONTEXT)

        asyncio.run(run())
        assert work.running == ("Full architectural review",)

    def test_a_held_sub_agent_that_stops_is_no_longer_held_and_its_report_is_owed_once(self) -> None:
        work = BackgroundWork()

        async def run() -> None:
            await _turn_ends(work, _REVIEW)
            await _stops(work, "a1")

        asyncio.run(run())
        assert work.running == ()
        assert work.reports_due == 1
        assert work.take_report_due()
        assert not work.take_report_due()

    def test_a_sub_agent_that_was_never_held_owes_no_report(self) -> None:
        work = BackgroundWork()
        asyncio.run(_stops(work, "foreground"))

        assert work.reports_due == 0

    def test_arming_keeps_the_hooks_already_on_the_options(self) -> None:
        kept = HookMatcher(hooks=[])
        options = ClaudeAgentOptions(hooks={"Stop": [kept], "PreToolUse": [kept]})

        work = BackgroundWork().armed_on(options)

        hooks = cast("dict[str, list[HookMatcher]]", options.hooks)
        assert hooks["Stop"][0] is kept
        assert hooks["Stop"][1].hooks == [work.on_stop]
        assert hooks["SubagentStop"][0].hooks == [work.on_subagent_stop]
        assert hooks["PreToolUse"] == [kept]


class _ReportingSession:
    """A session whose harness runs one turn by itself once the sub-agent it holds has stopped."""

    def __init__(self) -> None:
        self.prompts: list[str] = []
        self.reports = asyncio.Event()

    async def follow_up(self, prompt: str) -> None:
        self.prompts.append(prompt)
        self.reports.set()

    async def receive_response(self) -> AsyncIterator[object]:
        await self.reports.wait()
        self.reports.clear()
        yield assistant_text("the review found three things")
        yield result_message(result="the review found three things")


class _QueuedTurnsSession(_ReportingSession):
    """A session that answers each turn with the next text put on its stream, in the order they were put."""

    def __init__(self) -> None:
        super().__init__()
        self.turns: asyncio.Queue[str] = asyncio.Queue()

    async def receive_response(self) -> AsyncIterator[object]:
        text = await self.turns.get()
        yield assistant_text(text)
        yield result_message(result=text)


class _Held:
    def __init__(self, *, window: float, max_turns: int | None = 4, session: _ReportingSession | None = None) -> None:
        self.session = session or _ReportingSession()
        self.capture = StreamCapture()
        self.capture.observe(result_message(result="started the review"))
        self.live = LiveSessionController(LiveTask(7, 3, "coordinating", "claude_sdk", "m"), self.capture)
        self.live.bind(cast("Any", self.session))
        self.work = BackgroundWork()
        self.delivered: list[tuple[str, str]] = []
        policy = IdleWindowBudget(window, None).policy
        self.budget = IdleWindowBudget(
            window,
            None,
            on_turn_end=self._deliver,
            policy=policy if max_turns == policy.max_turns else type(policy)(window, max_turns=max_turns),
            background=self.work,
        )

    async def _deliver(self, outcome: HarnessOutcome, command_id: str) -> None:
        self.delivered.append((outcome.agent_text.rsplit("\n", 1)[-1], command_id))

    def hold(self) -> "asyncio.Task[HarnessOutcome]":
        return asyncio.create_task(
            hold_idle_window(
                cast("HarnessSession", self.session),
                self.capture,
                self.live,
                self.capture.outcome(),
                budget=self.budget,
            )
        )


class TestASessionHoldingARunningSubAgent:
    def test_it_stays_open_past_its_idle_window(self) -> None:
        async def run() -> tuple[bool, str]:
            held = _Held(window=0.05)
            await _turn_ends(held.work, _REVIEW)
            holding = held.hold()
            await asyncio.sleep(0.3)
            still_open = (not holding.done(), held.live.state)
            holding.cancel()
            return still_open

        assert asyncio.run(run()) == (True, "idle")

    def test_without_one_it_closes_at_its_idle_window(self) -> None:
        async def run() -> str:
            held = _Held(window=0.05)
            await asyncio.wait_for(held.hold(), 1)
            return held.live.state

        assert asyncio.run(run()) == "closed"

    def test_the_turn_its_harness_runs_when_the_sub_agent_stops_is_read_and_delivered(self) -> None:
        async def run() -> tuple[list[tuple[str, str]], str, str]:
            held = _Held(window=0.05)
            await _turn_ends(held.work, _REVIEW)
            holding = held.hold()
            await asyncio.sleep(0.2)
            await _stops(held.work, "a1")
            held.session.reports.set()
            outcome = await asyncio.wait_for(holding, 2)
            return held.delivered, outcome.agent_text, held.live.state

        delivered, agent_text, state = asyncio.run(run())

        assert delivered == [("the review found three things", UNASKED_TURN)]
        assert agent_text.endswith("the review found three things")
        assert state == "closed"

    def test_it_closes_at_its_idle_window_once_the_report_is_read(self) -> None:
        async def run() -> bool:
            held = _Held(window=0.05)
            await _turn_ends(held.work, _REVIEW)
            holding = held.hold()
            await _stops(held.work, "a1")
            held.session.reports.set()
            await asyncio.wait_for(holding, 2)
            return held.capture.result_message is not None

        assert asyncio.run(run())

    def test_a_report_that_never_comes_ends_the_session_at_its_idle_window_with_its_last_result_kept(self) -> None:
        async def run() -> tuple[str | None, list[tuple[str, str]]]:
            held = _Held(window=0.05)
            await _turn_ends(held.work, _REVIEW)
            holding = held.hold()
            await _stops(held.work, "a1")
            await asyncio.wait_for(holding, 2)
            result = held.capture.result_message
            return (result.result if result is not None else None), held.delivered

        assert asyncio.run(run()) == ("started the review", [])

    def test_a_spent_follow_up_count_does_not_close_it(self) -> None:
        async def run() -> tuple[bool, str]:
            held = _Held(window=5, max_turns=0)
            await _turn_ends(held.work, _REVIEW)
            holding = held.hold()
            await asyncio.sleep(0.1)
            still_open = (not holding.done(), held.live.state)
            holding.cancel()
            return still_open

        assert asyncio.run(run()) == (True, "idle")

    def test_it_still_takes_a_follow_up_and_its_answer_carries_the_follow_up_id(self) -> None:
        async def run() -> tuple[ControlOutcome, list[tuple[str, str]], bool]:
            held = _Held(window=0.05)
            await _turn_ends(held.work, _REVIEW)
            holding = held.hold()
            await asyncio.sleep(0.2)
            receipt = await held.live.follow_up("and?", command_id="c1", wait=1)
            await asyncio.sleep(0.1)
            still_open = not holding.done()
            holding.cancel()
            return receipt.outcome, held.delivered, still_open

        outcome, delivered, still_open = asyncio.run(run())

        assert outcome is ControlOutcome.ACCEPTED_NEW_TURN
        assert delivered == [("the review found three things", "c1")]
        assert still_open


class TestAFollowUpArrivingWhileTheReportIsBeingRead:
    def test_the_report_is_delivered_without_the_follow_up_id_and_the_answer_with_it(self) -> None:
        async def run() -> list[tuple[str, str]]:
            session = _QueuedTurnsSession()
            held = _Held(window=5, session=session)
            await _turn_ends(held.work, _REVIEW)
            holding = held.hold()
            await asyncio.sleep(0.05)
            await _stops(held.work, "a1")
            await asyncio.sleep(0.05)
            receipt = await held.live.follow_up("and?", command_id="c1", wait=1)
            assert receipt.outcome is ControlOutcome.ACCEPTED_NEW_TURN
            session.turns.put_nowait("the review found three things")
            session.turns.put_nowait("the answer to the follow-up")
            await asyncio.sleep(0.2)
            holding.cancel()
            return held.delivered

        assert asyncio.run(run()) == [
            ("the review found three things", UNASKED_TURN),
            ("the answer to the follow-up", "c1"),
        ]


class TestASessionWithNoIdleWindow:
    def test_it_opens_one_only_for_the_sub_agents_it_holds(self) -> None:
        work = BackgroundWork()
        assert not _opens_idle_window(IdleWindowBudget(0.0, None, background=work))
        _turn_ended(work, _REVIEW)
        assert _opens_idle_window(IdleWindowBudget(0.0, None, background=work))
        assert _opens_idle_window(IdleWindowBudget(60.0, None))


class TestClosingWithSubAgentsStillRunning:
    def test_an_admin_is_told_what_was_lost(self, monkeypatch: pytest.MonkeyPatch) -> None:
        sent: list[dict[str, Any]] = []
        monkeypatch.setattr(
            claude_background_work, "notify_user", lambda text, **kwargs: sent.append({"text": text, **kwargs})
        )

        announce_lost_background_work(75, "coordinating", ("Full architectural review of example-factory",))

        [notice] = sent
        assert "task 75" in notice["text"]
        assert "Full architectural review of example-factory" in notice["text"]
        assert notice["audience"] is NotifyAudience.ADMIN_ESCALATION
        assert notice["idempotency_key"].startswith("background-work-lost:75:")

    def test_nothing_is_said_when_nothing_was_running(self, monkeypatch: pytest.MonkeyPatch) -> None:
        sent: list[str] = []
        monkeypatch.setattr(claude_background_work, "notify_user", lambda text, **kwargs: sent.append(text))

        announce_lost_background_work(75, "coordinating", ())

        assert sent == []

    def test_a_notice_that_cannot_be_sent_does_not_break_the_close(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def refuse(text: str, **kwargs: object) -> bool:
            raise RuntimeError(text)

        monkeypatch.setattr(claude_background_work, "notify_user", refuse)

        announce_lost_background_work(75, "coordinating", ("review",))

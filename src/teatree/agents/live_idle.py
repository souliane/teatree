"""Keep a finished, capable harness session open for follow-up turns, and for the background sub-agents it holds.

The idle window and the follow-up count decide when an idle session gives its seat back. Neither closes a session
that still holds running background sub-agents: it stays open, and the turn its harness runs when one of them
stops is read and delivered like any other.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from time import monotonic
from typing import cast

from teatree.agents.claude_background_work import BackgroundWork
from teatree.agents.harness import HarnessSession
from teatree.agents.live_control import UNASKED_TURN, FollowUp, FollowUpSession, LiveSessionController
from teatree.agents.runner_stream import HarnessOutcome, StreamCapture, drain_turn
from teatree.agents.runner_usage import _attempt_usage, with_earlier_turn
from teatree.core.modelkit.phases import COORDINATING_PHASE
from teatree.core.modelkit.task_failure_taxonomy import FailureKind
from teatree.core.models.task_attempt import fits_its_window

logger = logging.getLogger(__name__)

#: How long a turn without its result waits for the command it left running: the longest a foreground command may take.
COMMAND_WAIT_SECONDS = 600.0
_CLOSED_CHECK_SECONDS = 1.0


@dataclass(frozen=True, slots=True)
class Arrival:
    """A message reaching a conversation whose session is open: where it was written and who wrote it."""

    in_its_thread: bool
    same_asker_level: bool
    same_sender: bool


@dataclass(frozen=True, slots=True)
class IdlePolicy:
    """How long a finished session stays open for follow-ups, how many it takes, and when it closes regardless."""

    window_seconds: float | None
    max_turns: int | None = 4
    idle_counts_against_runtime: bool = True
    yields_when_idle: bool = False
    serves_every_thread: bool = False
    #: The share of its model's window, in percent, a conversation may reach before it hands over to a fresh one.
    rolls_over_at_percent: float | None = None

    def rolls_over(self, context_tokens: int | None, window_tokens: int | None) -> bool:
        if self.rolls_over_at_percent is None or context_tokens is None or window_tokens is None:
            return False
        return context_tokens * 100 >= self.rolls_over_at_percent * window_tokens

    def takes(self, arrival: Arrival, *, idle: bool) -> bool:
        """Whether the open session takes the message; the read-only limits are per run, so never across levels.

        A busy session steers only its own thread's message into the running turn, whose answer goes to that thread;
        one serving every thread queues another thread's message as its next turn.
        """
        if not arrival.same_asker_level:
            return False
        if arrival.in_its_thread or self.serves_every_thread:
            return True
        return idle and self.yields_when_idle and arrival.same_sender

    def closes_for_a_waiting_task(self, *, idle: bool, another_waits: Callable[[], bool]) -> bool:
        return self.yields_when_idle and idle and another_waits()


STANDARD_IDLE_POLICY = IdlePolicy(window_seconds=60.0)
#: An idle colleague coordinator gives its seat back, so a message its route could not hand it starts a fresh task.
COORDINATOR_IDLE_SECONDS = 600.0
_COLLEAGUE_COORDINATOR_POLICY = IdlePolicy(
    window_seconds=COORDINATOR_IDLE_SECONDS,
    max_turns=None,
    idle_counts_against_runtime=False,
    yields_when_idle=True,
)
#: The factory's one coordinator stays open until it drains, yields to a waiting admin task or dies.
RESIDENT_COORDINATOR_POLICY = replace(_COLLEAGUE_COORDINATOR_POLICY, window_seconds=None, serves_every_thread=True)
RESIDENT_ROLLOVER_FRACTION = 0.8


def idle_policy_for(phase: str, *, resident: bool = False) -> IdlePolicy:
    if phase != COORDINATING_PHASE:
        return STANDARD_IDLE_POLICY
    if not resident:
        return _COLLEAGUE_COORDINATOR_POLICY
    return replace(RESIDENT_COORDINATOR_POLICY, rolls_over_at_percent=RESIDENT_ROLLOVER_FRACTION * 100)


@dataclass(frozen=True, slots=True)
class IdleWindowBudget:
    seconds: float | None
    deadline: float | None
    compaction_stopped: Callable[[], bool] | None = None
    on_turn_end: Callable[[HarnessOutcome, str], Awaitable[None]] | None = None
    policy: IdlePolicy = STANDARD_IDLE_POLICY
    on_turn_start: Callable[[str], Awaitable[None]] | None = None
    background: BackgroundWork | None = None


@dataclass(frozen=True, slots=True)
class RefusalFollowUp:
    """A refusal the finished turn earned that its own agent can fix: the failure kind, the refusal and what to say."""

    kind: str
    error: str
    prompt: str


type RefusalCheck = Callable[[HarnessOutcome], RefusalFollowUp | None]


def fits_its_model_window(outcome: HarnessOutcome) -> bool:
    """Whether the run's conversation still fits the window of the model that served it."""
    return fits_its_window(outcome.context_tokens, _attempt_usage(outcome.result_message).context_window_tokens)


def reached_the_rollover_bound(outcome: HarnessOutcome, policy: IdlePolicy) -> bool:
    return policy.rolls_over(outcome.context_tokens, _attempt_usage(outcome.result_message).context_window_tokens)


def can_idle(session: HarnessSession, outcome: HarnessOutcome, live: LiveSessionController) -> bool:
    fits = fits_its_model_window(outcome)
    if not fits:
        logger.warning(
            "Task %s: no idle window, the conversation of %s tokens has filled its model's window",
            live.task.pk,
            outcome.context_tokens,
        )
    return fits and can_follow_up(session, outcome, live)


def ended_cleanly(outcome: HarnessOutcome) -> bool:
    result = outcome.result_message
    return (
        outcome.stuck_reason is None
        and not outcome.compaction_stopped
        and not outcome.cut_short
        and not outcome.round_handoff
        and result is not None
        and not result.is_error
    )


def can_follow_up(session: HarnessSession, outcome: HarnessOutcome, live: LiveSessionController) -> bool:
    return isinstance(session, FollowUpSession) and live.state != "closed" and ended_cleanly(outcome)


async def hold_idle_window(
    session: HarnessSession,
    capture: StreamCapture,
    live: LiveSessionController,
    outcome: HarnessOutcome,
    *,
    budget: IdleWindowBudget,
) -> HarnessOutcome:
    try:
        if not isinstance(session, FollowUpSession):
            return outcome
        return await _IdleWindow(session, capture, live, budget).hold(outcome)
    finally:
        live.close()


@dataclass(slots=True)
class _IdleWindow:
    """One session's idle window: its follow-up turns, and the turns its harness runs for a stopped sub-agent."""

    session: FollowUpSession
    capture: StreamCapture
    live: LiveSessionController
    budget: IdleWindowBudget
    #: The read of the turn the harness runs by itself once a held sub-agent stops. The next result on the stream
    #: is its; a follow-up that arrives meanwhile is answered by the turn after it.
    report: asyncio.Task[HarnessOutcome] | None = None
    #: Whether the last wait ended because its time was over, not because something happened.
    lapsed: bool = False

    async def hold(self, outcome: HarnessOutcome) -> HarnessOutcome:
        try:
            turns = len(outcome.settled_refusals)
            while self._stays_open(outcome, turns):
                window = self.live.begin_idle()
                await self.live.start_queued_turn()
                follow_up = await self._wait(window, after=outcome)
                reported = self.report is not None and self.report.done()
                if reported:
                    outcome = await self._deliver_report()
                if follow_up is not None and ended_cleanly(outcome):
                    turns += 1
                    turn = await self._take(follow_up, after=outcome)
                    if turn is None:
                        break
                    outcome = turn
                elif not reported and self.lapsed:
                    break
                if outcome.stuck_reason is not None or outcome.compaction_stopped:
                    break
            return replace(outcome, rolled_over=reached_the_rollover_bound(outcome, self.budget.policy))
        finally:
            if self.report is not None:
                self.report.cancel()
                self.capture.result_message = outcome.result_message

    def _sub_agents_run(self) -> bool:
        return self.budget.background is not None and bool(self.budget.background.running)

    def _report_is_owed(self) -> bool:
        background = self.budget.background
        return self.report is not None or (background is not None and background.reports_due > 0)

    def _stays_open(self, outcome: HarnessOutcome, turns: int) -> bool:
        """Running sub-agents hold the session whatever the window and turn count; an owed report keeps the window."""
        if self.budget.deadline is not None and self.budget.deadline <= monotonic():
            return False
        if self._sub_agents_run():
            return can_follow_up(self.session, outcome, self.live)
        remaining = _remaining(self.budget)
        in_window = remaining is None or remaining > 0
        if self._report_is_owed():
            return in_window and can_follow_up(self.session, outcome, self.live)
        cap = self.budget.policy.max_turns
        return (
            in_window
            and (cap is None or turns < cap)
            and can_idle(self.session, outcome, self.live)
            and not reached_the_rollover_bound(outcome, self.budget.policy)
        )

    async def _wait(self, window: asyncio.Future[FollowUp | None], *, after: HarnessOutcome) -> FollowUp | None:
        """The next follow-up; ``None`` once the window is over, a held sub-agent stopped or its report was read."""
        background = self.budget.background
        if background is None:
            return await self._wait_for_a_follow_up(window, _remaining(self.budget))
        if self.report is None and background.take_report_due():
            self.report = asyncio.create_task(self._read_turn(after))
        seconds = _until_deadline(self.budget) if background.running else _remaining(self.budget)
        if self.report is None and not background.running:
            return await self._wait_for_a_follow_up(window, seconds)
        changed = asyncio.ensure_future(background.wait_change())
        try:
            done, _ = await asyncio.wait(
                {window, changed} | ({self.report} if self.report is not None else set()),
                timeout=seconds,
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            changed.cancel()
        self.lapsed = not done
        return await self.live.wait_idle(window, 0)

    async def _wait_for_a_follow_up(
        self, window: asyncio.Future[FollowUp | None], seconds: float | None
    ) -> FollowUp | None:
        follow_up = await self.live.wait_idle(window, seconds)
        self.lapsed = follow_up is None
        return follow_up

    async def _read_turn(self, after: HarnessOutcome) -> HarnessOutcome:
        """Read the next turn to its result; the runtime ceiling ends a wait for a follow-up, never this read."""
        return await _drain_next_turn(
            self.session, self.capture, self.live, replace(self.budget, deadline=None), after=after
        )

    async def _deliver_report(self) -> HarnessOutcome:
        """The report read, delivered as an unasked turn: no owner message asked for it."""
        report, self.report = cast("asyncio.Task[HarnessOutcome]", self.report), None
        outcome = await report
        if self.budget.on_turn_end is not None:
            await self.budget.on_turn_end(outcome, UNASKED_TURN)
        return outcome

    async def _take(self, follow_up: FollowUp, *, after: HarnessOutcome) -> HarnessOutcome | None:
        if not await _start_follow_up(self.session, follow_up, self.live, self.budget):
            return None
        if self.budget.on_turn_start is not None and follow_up.command_id not in {"", UNASKED_TURN}:
            await self.budget.on_turn_start(follow_up.command_id)
        if self.report is not None:
            after = await self._deliver_report()
            if after.stuck_reason is not None or after.compaction_stopped:
                return after
        outcome = await _drain_next_turn(self.session, self.capture, self.live, self.budget, after=after)
        if self.budget.on_turn_end is not None:
            await self.budget.on_turn_end(outcome, follow_up.command_id)
        return outcome


def _until_deadline(budget: IdleWindowBudget) -> float | None:
    return None if budget.deadline is None else max(0.0, budget.deadline - monotonic())


def _remaining(budget: IdleWindowBudget) -> float | None:
    if budget.deadline is None:
        return budget.seconds
    left = budget.deadline - monotonic()
    return left if budget.seconds is None else min(budget.seconds, left)


@dataclass(frozen=True, slots=True)
class RefusalFollowUps:
    """Tells a finished turn its refusal in the session that earned it, so no new seat is spent on it."""

    session: HarnessSession
    capture: StreamCapture
    live: LiveSessionController
    budget: IdleWindowBudget
    refusal_for: Callable[[HarnessOutcome], Awaitable[RefusalFollowUp | None]]

    async def settle(self, outcome: HarnessOutcome) -> HarnessOutcome:
        """One follow-up per distinct refusal, until it clears, repeats or the session's turn cap is spent."""
        session, live, budget = self.session, self.live, self.budget
        corrected: set[str] = set()
        while isinstance(session, FollowUpSession) and self._may_follow_up(session, outcome):
            refusal = await self.refusal_for(outcome)
            if refusal is None:
                break
            if self._waits_for_a_command(refusal):
                if (turn := await self._turn_after_its_command(outcome)) is not None:
                    outcome = turn
                    continue
                if live.state == "closed":
                    break
            if refusal.error in corrected:
                break
            corrected.add(refusal.error)
            try:
                await _send_before_deadline(session, refusal.prompt, budget)
            except Exception:
                logger.warning("Task %s: the refusal follow-up was not accepted", live.task.pk, exc_info=True)
                live.close()
                break
            outcome = await _drain_next_turn(session, self.capture, live, budget, after=outcome)
            outcome = replace(
                outcome,
                settled_refusals=(*outcome.settled_refusals, refusal.kind),
                repair_failed=not ended_cleanly(outcome),
            )
            if outcome.repair_failed:
                live.close()
                break
        return outcome

    def _may_follow_up(self, session: FollowUpSession, outcome: HarnessOutcome) -> bool:
        cap, deadline = self.budget.policy.max_turns, self.budget.deadline
        return (
            (cap is None or len(outcome.settled_refusals) < cap)
            and can_follow_up(session, outcome, self.live)
            and (deadline is None or deadline > monotonic())
        )

    def _waits_for_a_command(self, refusal: RefusalFollowUp) -> bool:
        background = self.budget.background
        return refusal.kind == FailureKind.NO_RESULT_ENVELOPE and background is not None and background.command_runs

    async def _turn_after_its_command(self, outcome: HarnessOutcome) -> HarnessOutcome | None:
        """The turn the harness runs by itself once a background command ends; ``None`` when none starts in time."""
        capture, live = self.capture, self.live
        turn = asyncio.create_task(_drain_next_turn(self.session, capture, live, self.budget, after=outcome))
        last_event, until = capture.last_event_at, monotonic() + COMMAND_WAIT_SECONDS
        try:
            while not turn.done():
                started = capture.last_event_at != last_event
                if not started and (live.state == "closed" or monotonic() >= until):
                    break
                await asyncio.wait({turn}, timeout=_CLOSED_CHECK_SECONDS)
            return turn.result() if turn.done() else None
        finally:
            if not turn.done():
                turn.cancel()
                capture.result_message = outcome.result_message


async def _send_before_deadline(session: FollowUpSession, prompt: str, budget: IdleWindowBudget) -> None:
    await asyncio.wait_for(
        session.follow_up(prompt), timeout=None if budget.deadline is None else max(0, budget.deadline - monotonic())
    )


async def _drain_next_turn(
    session: HarnessSession,
    capture: StreamCapture,
    live: LiveSessionController,
    budget: IdleWindowBudget,
    *,
    after: HarnessOutcome,
) -> HarnessOutcome:
    capture.result_message = None
    turn = await _drain_follow_up(session, capture, live, budget)
    if turn.result_message is None:
        capture.result_message = after.result_message
        result = after.result_message
    else:
        result = with_earlier_turn(
            turn.result_message, after.result_message, cost_per_turn=live.task.harness == "pydantic_ai"
        )
    return replace(turn, result_message=result, settled_refusals=after.settled_refusals)


async def _start_follow_up(
    session: FollowUpSession, follow_up: FollowUp, live: LiveSessionController, budget: IdleWindowBudget
) -> bool:
    if live.state == "closed":
        return False
    starting = asyncio.create_task(session.follow_up(follow_up.prompt))
    try:
        start_wait = (
            follow_up.wait if budget.deadline is None else min(follow_up.wait, max(0, budget.deadline - monotonic()))
        )
        done, _ = await asyncio.wait({starting}, timeout=start_wait)
    finally:
        if not starting.done():
            starting.cancel()
    error = starting.exception() if done and not starting.cancelled() else TimeoutError()
    if error is not None:
        if not follow_up.started.done():
            follow_up.started.set_result(error if isinstance(error, Exception) else RuntimeError("start cancelled"))
        live.close()
        return False
    if follow_up.started.done():
        return False
    follow_up.started.set_result(None)
    return True


async def _drain_follow_up(
    session: HarnessSession, capture: StreamCapture, live: LiveSessionController, budget: IdleWindowBudget
) -> HarnessOutcome:
    try:
        drain_wait = None if budget.deadline is None else max(0, budget.deadline - monotonic())
        outcome = await asyncio.wait_for(drain_turn(session, capture), timeout=drain_wait)
    except TimeoutError:
        return capture.outcome(stuck_reason="runtime ceiling exceeded during follow-up turn")
    except Exception as exc:
        logger.warning("Task %s: follow-up turn failed", live.task.pk, exc_info=True)
        return capture.outcome(stuck_reason=f"follow-up turn failed: {type(exc).__name__}")
    if budget.compaction_stopped is not None and budget.compaction_stopped():
        return replace(outcome, compaction_stopped=True)
    if outcome.result_message is None:
        return replace(outcome, stuck_reason="follow-up turn ended without a result")
    return outcome

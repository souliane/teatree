"""Lease heartbeat and watchdog driving for one open harness session."""

import asyncio
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from functools import partial
from typing import Any

from claude_agent_sdk import ClaudeAgentOptions
from django.db import DatabaseError

from teatree.agents.claude_background_work import BackgroundWork, announce_lost_background_work, arm_background_work
from teatree.agents.claude_checkout_read_jail import arm_checkout_read_jail
from teatree.agents.compaction_guard import GuardedHarness
from teatree.agents.harness import Harness, HarnessSession
from teatree.agents.heartbeat_reads import (
    another_coordinator_waits_closing_connection,
    checked_closing_connection,
    delivered_closing_connection,
    started_closing_connection,
)
from teatree.agents.live_binding import bound_task_mailbox
from teatree.agents.live_control import (
    ControlOutcome,
    ControlReceipt,
    LiveFence,
    LiveReceipts,
    LiveSessionController,
    LiveTask,
    RejectCode,
)
from teatree.agents.live_idle import (
    IdlePolicy,
    IdleWindowBudget,
    RefusalCheck,
    RefusalFollowUp,
    RefusalFollowUps,
    ended_cleanly,
    hold_idle_window,
)
from teatree.agents.live_registry import shared_registry
from teatree.agents.resume_directions import wake_after_direction_settles
from teatree.agents.round_ceiling import RoundCeiling
from teatree.agents.runner_stream import HarnessOutcome, StreamCapture, _collect
from teatree.agents.runner_watchdog import LoopWatchdog
from teatree.agents.session_lineage import LINEAGE_HARNESS
from teatree.agents.session_pointer import store_session_pointer
from teatree.core.coordinator_turn import is_resident_coordinator
from teatree.core.managers_task_claim import drain_block_reason
from teatree.core.modelkit.phases import COORDINATING_PHASE, is_coordinating
from teatree.core.models import LeaseLostError, SessionCommand, Task, Ticket
from teatree.core.models.thread_binding import DirectionMismatchError, NoReplayOriginError
from teatree.core.worktree.occupancy import WorktreeOccupancyLostError, renew_ticket_checkout, task_holder_id
from teatree.generation import current_generation
from teatree.utils.thread_db import close_thread_db_connections

logger = logging.getLogger(__name__)

LeaseRenewer = Callable[[Task], None]

#: Beats a drain waits on an open tool call, so a push or merge is not cut in half yet the wait fits the drain grace.
CHECKPOINT_MAX_DEFER_BEATS = 3
HEARTBEAT_INTERVAL_SECONDS = 60
CHECKPOINT_GRACE_SECONDS = HEARTBEAT_INTERVAL_SECONDS * (CHECKPOINT_MAX_DEFER_BEATS + 2)


@dataclass(frozen=True, slots=True)
class HeartbeatRuntime:
    watchdog: LoopWatchdog
    heartbeat_interval: float
    renew_lease: LeaseRenewer
    drain_reason: Callable[[], str]
    idle_policy: IdlePolicy | None = None
    store_session: Callable[[Task, str], bool] = store_session_pointer
    directions: tuple[str, ...] | None = None


def renew_lease_closing_connection(task: Task, *, lease_seconds: int) -> None:
    """Renew task/worktree leases and close this worker thread's DB connection."""
    try:
        task.renew_lease(lease_seconds=lease_seconds)
        if task.ticket_id is not None:
            renew_ticket_checkout(task.ticket, holder=task_holder_id(task), holder_session=task.claimed_by_session)
    except WorktreeOccupancyLostError as exc:
        msg = f"lease lost for task {task.pk}: {exc}"
        raise LeaseLostError(msg) from exc
    finally:
        close_thread_db_connections()


def _ticket_closing_connection(task: Task) -> Ticket:
    try:
        return task.ticket
    finally:
        close_thread_db_connections()


def drain_reason_closing_connection() -> str:
    try:
        return drain_block_reason()
    finally:
        close_thread_db_connections()


def _takes_hooks(harness: Harness) -> bool:
    capabilities = getattr(getattr(harness, "harness", harness), "capabilities", None)
    return capabilities is not None and bool(capabilities.hooks)


def _arm_round_ceiling(task: Task, options: ClaudeAgentOptions, harness: Harness) -> RoundCeiling:
    """A hook runtime has the round start refused; any other is stopped by the driver as the round starts."""
    ceiling = RoundCeiling(
        enforce_by_observation=not _takes_hooks(harness),
        phase=task.phase,
        resident_coordinator=is_resident_coordinator(task),
    )
    if not ceiling.enforces_by_observation:
        hooks = dict(options.hooks or {})
        hooks["PreToolUse"] = [*hooks.get("PreToolUse", []), ceiling.matcher()]
        options.hooks = hooks
    return ceiling


def _live_task(task: Task, options: ClaudeAgentOptions, harness: Harness) -> LiveTask:
    minted = LiveFence.mint()
    return LiveTask(
        pk=task.pk,
        ticket=task.ticket_id,
        phase=task.phase,
        harness=harness.name if isinstance(harness, GuardedHarness) else type(harness).__name__,
        model=options.model or "",
        fence=LiveFence(minted.attempt, task.claimed_generation or current_generation()),
    )


@dataclass
class _ClaimCheck:
    """Whether the run's task claim still holds before a queued or idle turn starts; ``lost`` names a lost one."""

    task: Task
    renew_lease: LeaseRenewer
    lost: str | None = None

    async def holds(self) -> bool:
        return await asyncio.to_thread(self._renewed)

    def _renewed(self) -> bool:
        try:
            self.renew_lease(self.task)
        except LeaseLostError as exc:
            self.lost = str(exc)
            return False
        try:
            holds = Task.objects.filter(pk=self.task.pk, claimed_generation=self.task.claimed_generation).exists()
            if not holds:
                self.lost = f"lease lost for task {self.task.pk}: worker generation moved on"
            return holds
        finally:
            close_thread_db_connections()


@dataclass(frozen=True, slots=True)
class _TaskDirections:
    """What earlier runs of a claimed task were told, and the keeper of each direction this run takes."""

    task: Task
    given: tuple[str, ...]

    @classmethod
    async def of(cls, task: Task, snapshot: tuple[str, ...] | None) -> "_TaskDirections":
        if snapshot is not None:
            return cls(task, snapshot)
        if task._state.adding or not task.claimed_at:  # noqa: SLF001 — Django's own mark of a row not saved yet
            return cls(task, ())
        return cls(task, tuple(await asyncio.to_thread(_words_closing_connection, task)))

    async def reserve(self, text: str, command_id: str, kind: str, *, queued: bool) -> ControlReceipt | None:
        if self.task._state.adding or not self.task.claimed_at:  # noqa: SLF001 — Django's own mark of a row not saved yet
            if self.task.status == Task.Status.CLAIMED:
                return ControlReceipt.rejected(command_id, self.task.pk, RejectCode.STALE_COMMAND)
            return None
        return await asyncio.to_thread(self._reserve, text, command_id, kind, queued=queued)

    def _reserve(self, text: str, command_id: str, kind: str, *, queued: bool) -> ControlReceipt | None:
        try:
            prior = SessionCommand.reserve(self.task, text, command_id, kind, queued=queued)
            if prior == SessionCommand.STALE_COMMAND:
                return ControlReceipt.rejected(command_id, self.task.pk, RejectCode.STALE_COMMAND)
            return ControlReceipt(command_id, self.task.pk, ControlOutcome(prior)) if prior else None
        except DirectionMismatchError:
            return LiveReceipts.reused_for_another_input(command_id, self.task.pk)
        except NoReplayOriginError:
            return ControlReceipt.rejected(command_id, self.task.pk, RejectCode.NOT_IDLE)
        finally:
            close_thread_db_connections()

    async def keep(self, text: str, command_id: str, outcome: str) -> None:
        if self.task.claimed_at:
            await asyncio.to_thread(_kept_closing_connection, self.task, text, command_id, outcome)


def _words_closing_connection(task: Task) -> list[str]:
    try:
        return SessionCommand.words_for_the_next_run(task)
    finally:
        close_thread_db_connections()


def _kept_closing_connection(task: Task, text: str, command_id: str, outcome: str) -> None:
    try:
        SessionCommand.keep(task, text, command_id=command_id, outcome=outcome)
        try:
            wake_after_direction_settles(task.pk)
        except DatabaseError:
            logger.warning("Task %s: the direction settled and its timed retry remains queued", task.pk, exc_info=True)
    finally:
        close_thread_db_connections()


@dataclass
class _Heartbeat:
    """One run's beat: renew its lease, then interrupt it on a lost lease, a deploy drain or a watchdog breach."""

    task: Task
    runtime: HeartbeatRuntime
    live: LiveSessionController
    capture: StreamCapture
    started_at: float
    breach: list[str] = field(default_factory=list)
    lease_lost: bool = False
    checkpointed: bool = False
    deferred_beats: int = 0
    stored_session: str = ""
    harness: str = ""
    refusal_check: RefusalCheck | None = None
    delivered_parts: int = 0
    was_idle: bool = False
    turn_command: str = ""

    async def run(self) -> None:
        try:
            while True:
                await asyncio.sleep(self.runtime.heartbeat_interval)
                if await self._lost_the_lease():
                    continue
                await self._store_session()
                self._leave_idle_out_of_the_clocks()
                if self.live.idle:
                    await self._close_idle_on_drain()
                    await self._close_idle_for_a_waiting_task()
                    continue
                # An interrupted run holds its claim until it ends, so only the lease is renewed from here on.
                if self.breach or await self._checkpointed():
                    continue
                await self._breached()
        finally:
            await asyncio.to_thread(close_thread_db_connections)

    def folded(self, outcome: HarnessOutcome) -> HarnessOutcome:
        if self.live.paused:
            return replace(outcome, stuck_reason="operator pause", paused=True, paused_by=self.live.paused_by)
        if self.breach and (outcome.stuck_reason is None or outcome.repair_failed):
            return replace(
                outcome, stuck_reason=self.breach[0], lease_lost=self.lease_lost, checkpointed=self.checkpointed
            )
        return outcome

    async def checkpoint_failed_tool(self, outcome: HarnessOutcome) -> HarnessOutcome:
        message = outcome.result_message
        if self.breach or self.live.paused or outcome.driver_ended or outcome.stuck_reason is not None:
            return outcome
        if not self.capture.tool_in_flight or message is None or not message.is_error:
            return outcome
        if message.api_error_status is not None or outcome.rate_limit_info is not None:
            return outcome
        try:
            drain = await asyncio.to_thread(self.runtime.drain_reason)
        except Exception:
            logger.warning(
                "Drain check failed for task %s; the failed run stays a failure", self.task.pk, exc_info=True
            )
            return outcome
        return replace(outcome, stuck_reason=f"checkpoint: {drain}", checkpointed=True) if drain else outcome

    async def settle_first_turn(
        self, session: HarnessSession, outcome: HarnessOutcome, budget: IdleWindowBudget
    ) -> HarnessOutcome:
        outcome = await self.checkpoint_failed_tool(outcome)
        return await RefusalFollowUps(session, self.capture, self.live, budget, self.refusal_for).settle(outcome)

    async def deliver_turn(self, outcome: HarnessOutcome, command_id: str = "") -> None:
        """A coordinating turn's answer is posted as the turn ends, never after the idle window that follows it."""
        self.turn_command = command_id
        parts = self.capture.text_parts
        text = "\n".join(parts[self.delivered_parts :])
        self.delivered_parts = len(parts)
        if self.task.phase != COORDINATING_PHASE or not ended_cleanly(outcome):
            return
        try:
            await asyncio.to_thread(delivered_closing_connection, self.task, text, command_id)
        except Exception:
            logger.warning("Task %s: the answer of a finished turn was not delivered", self.task.pk, exc_info=True)

    async def start_queued_turn(self, command_id: str) -> None:
        try:
            await asyncio.to_thread(started_closing_connection, self.task, command_id)
        except Exception:
            logger.warning(
                "Task %s: the start of queued turn %s was not recorded", self.task.pk, command_id, exc_info=True
            )

    async def refusal_for(self, outcome: HarnessOutcome) -> RefusalFollowUp | None:
        """What the finished turn is told; nothing when the run is ending or the check fails (the recorder decides)."""
        check = self.refusal_check
        if check is None or self.breach or self.live.paused:
            return None
        try:
            if await asyncio.to_thread(self.runtime.drain_reason):
                return None
            return await asyncio.to_thread(checked_closing_connection, check, outcome)
        except Exception:
            logger.warning("Refusal check failed for task %s; the recorder decides", self.task.pk, exc_info=True)
            return None

    def _leave_idle_out_of_the_clocks(self) -> None:
        policy = self.runtime.idle_policy
        if policy is None or policy.idle_counts_against_runtime:
            return
        if self.capture.round_ceiling is not None:
            self.capture.round_ceiling.idle_observed(idle=self.live.idle)
        if self.live.idle:
            self.was_idle = True
        elif self.was_idle:
            self.started_at = time.monotonic()
            self.was_idle = False

    async def _store_session(self) -> None:
        """Keep the harness session on the task's own row while the run is alive, so a crash can resume it."""
        session_id = self.capture.session_id
        # The session row is the Claude SDK lineage: a Claude retry resumes whatever id it holds.
        if self.harness != LINEAGE_HARNESS or not session_id or session_id == self.stored_session:
            return
        try:
            await asyncio.to_thread(self.runtime.store_session, self.task, session_id)
        except Exception:
            logger.warning("Storing the session of task %s failed; the next beat retries", self.task.pk, exc_info=True)
            return
        self.stored_session = session_id

    async def _interrupt(self, reason: str) -> bool:
        self.breach.append(reason)
        await self.live.interrupt()
        return True

    async def _lost_the_lease(self) -> bool:
        try:
            await asyncio.to_thread(self.runtime.renew_lease, self.task)
        except LeaseLostError as exc:
            # The flags name what FIRST interrupted the run; a lost claim re-interrupts every beat until the drive ends.
            if self.breach:
                await self.live.interrupt()
                return True
            self.lease_lost = True
            logger.warning("Task %s lease lost; interrupting run", self.task.pk)
            return await self._interrupt(str(exc))
        except Exception:
            logger.warning("Heartbeat failed for task %s", self.task.pk, exc_info=True)
        return False

    async def restate_directions(self) -> None:
        try:
            await self.live.restate_after_compaction()
        except Exception:
            logger.warning("Task %s: directions could not be restated after compaction", self.task.pk, exc_info=True)

    async def _checkpointed(self) -> bool:
        try:
            drain = await asyncio.to_thread(self.runtime.drain_reason)
        except Exception:
            logger.warning("Drain check failed for task %s; the run continues", self.task.pk, exc_info=True)
            return False
        if not drain:
            return False
        if self.capture.tool_in_flight and self.deferred_beats < CHECKPOINT_MAX_DEFER_BEATS:
            self.deferred_beats += 1
            return False
        self.checkpointed = True
        logger.warning("Task %s checkpointing for a drain: %s", self.task.pk, drain)
        return await self._interrupt(f"checkpoint: {drain}")

    async def _close_idle_on_drain(self) -> None:
        try:
            drain = await asyncio.to_thread(self.runtime.drain_reason)
        except Exception:
            logger.warning("Drain check failed for task %s; the idle window continues", self.task.pk, exc_info=True)
            return
        if drain:
            self.live.close()

    async def _close_idle_for_a_waiting_task(self) -> None:
        policy = self.runtime.idle_policy
        if policy is None:
            return
        try:
            yields = await asyncio.to_thread(
                policy.closes_for_a_waiting_task,
                idle=self.live.idle,
                another_waits=lambda: another_coordinator_waits_closing_connection(self.task),
            )
        except Exception:
            logger.warning("Seat check failed for task %s; the idle window continues", self.task.pk, exc_info=True)
            return
        if yields:
            self.live.close()

    async def _breached(self) -> bool:
        reason = self.runtime.watchdog.breach_reason(elapsed_seconds=time.monotonic() - self.started_at)
        if not reason:
            return False
        logger.warning("Watchdog interrupting stuck task %s: %s", self.task.pk, reason)
        return await self._interrupt(reason)


def _opens_idle_window(budget: IdleWindowBudget) -> bool:
    """A session with no idle window still stays open for the background sub-agents it holds."""
    return budget.seconds != 0 or (budget.background is not None and bool(budget.background.running))


async def _announce_lost_background_work(task: Task, background: BackgroundWork | None) -> None:
    """Called as the session closes: whatever is still running then is lost with it, and an admin is told."""
    if background is not None and background.running:
        await asyncio.to_thread(_announced_closing_connection, task, background.running)


def _announced_closing_connection(task: Task, lost: tuple[str, ...]) -> None:
    try:
        announce_lost_background_work(task.pk, task.phase, lost)
    finally:
        close_thread_db_connections()


def _idle_budget(
    runtime: HeartbeatRuntime, beat: _Heartbeat, started_at: float, compaction_stopped: Callable[[], bool]
) -> IdleWindowBudget:
    policy = runtime.idle_policy or IdlePolicy(window_seconds=0.0)
    deadline = started_at + runtime.watchdog.max_runtime_seconds if policy.idle_counts_against_runtime else None
    return IdleWindowBudget(
        policy.window_seconds,
        deadline,
        compaction_stopped,
        beat.deliver_turn,
        policy,
        beat.start_queued_turn,
        beat.capture.background,
    )


def _first_overlay_hook(name: str) -> Callable[..., Any] | None:
    from teatree.core.overlay_loader import get_all_overlays

    return next(filter(None, (getattr(overlay, name) for overlay in get_all_overlays().values())), None)


def _compaction_stopped(harness: Harness) -> bool:
    return isinstance(harness, GuardedHarness) and harness.guard.stopped_run


async def drive_with_heartbeat(
    task: Task,
    prompt: str,
    options: ClaudeAgentOptions,
    harness: Harness,
    *,
    runtime: HeartbeatRuntime,
) -> HarnessOutcome:
    """Drive one session while renewing ownership and enforcing watchdog ceilings."""
    if (agent_env := _first_overlay_hook("agent_env")) is not None:
        options.env = {**(options.env or {}), **agent_env(task)}

    if is_coordinating(task.phase):
        await asyncio.to_thread(_ticket_closing_connection, task)
    started_at = time.monotonic()
    arm_checkout_read_jail(task.phase, options, takes_hooks=_takes_hooks(harness))
    capture = StreamCapture(
        round_ceiling=_arm_round_ceiling(task, options, harness)
        if (arm_session_guard := _first_overlay_hook("arm_session_guard")) is None
        else arm_session_guard(task, options, harness),
        background=arm_background_work(options, harness),
    )

    registry = shared_registry()
    live_task = _live_task(task, options, harness)
    claim = _ClaimCheck(task, runtime.renew_lease)
    try:
        directions = await _TaskDirections.of(task, runtime.directions)
    except DatabaseError:
        logger.warning("Task %s: deferring until its directions can be read", task.pk, exc_info=True)
        return HarnessOutcome(
            agent_text="", result_message=None, stuck_reason="directions unavailable", checkpointed=True
        )
    compaction_stopped = partial(_compaction_stopped, harness)

    with bound_task_mailbox(options, live_task):
        async with (
            registry.attach(
                live_task,
                capture,
                claim_live=claim.holds if task.claimed_at else None,
                queues_next_turn=runtime.idle_policy is not None and runtime.idle_policy.serves_every_thread,
            ) as live,
            harness.open(options) as session,
        ):
            live.bind(session)
            live.adopt_directions(directions.given, keep=directions.keep, reserve=directions.reserve)
            beat = _Heartbeat(
                task=task,
                runtime=runtime,
                live=live,
                capture=capture,
                started_at=started_at,
                harness=live_task.harness,
                refusal_check=harness.refusal_check if isinstance(harness, GuardedHarness) else None,
            )
            capture.on_compaction = beat.restate_directions
            heartbeat_task = asyncio.create_task(beat.run())
            try:
                outcome = await asyncio.wait_for(
                    _collect(session, prompt, capture), timeout=runtime.watchdog.max_runtime_seconds
                )
                budget = _idle_budget(runtime, beat, started_at, compaction_stopped)
                if not compaction_stopped():
                    outcome = await beat.settle_first_turn(session, outcome, budget)
                    await beat.deliver_turn(outcome)
                if _opens_idle_window(budget) and not compaction_stopped():
                    outcome = await hold_idle_window(session, capture, live, outcome, budget=budget)
            except TimeoutError:
                await live.interrupt()
                elapsed = time.monotonic() - started_at
                reason = runtime.watchdog.breach_reason(elapsed_seconds=elapsed) or (
                    f"runtime ceiling exceeded: ran {elapsed:.0f}s without exiting"
                )
                outcome = capture.outcome(stuck_reason=reason)
            finally:
                heartbeat_task.cancel()
                await _announce_lost_background_work(task, capture.background)

    ended = replace(outcome, turn_command=beat.turn_command)
    return beat.folded(
        replace(ended, stuck_reason=claim.lost, lease_lost=True)
        if claim.lost is not None and ended.stuck_reason is None
        else ended
    )

"""Harness-neutral mid-run control of one live session: typed outcomes, receipts and the controller.

A receipt records SESSION ACCEPTANCE — the harness took the input into the running turn — never
model obedience. The only per-harness surface is :class:`SteerableSession`.
"""

import asyncio
import logging
import socket
from collections import deque
from collections.abc import Awaitable, Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from time import monotonic
from typing import Protocol, runtime_checkable

from teatree.agents import live_task
from teatree.agents.live_framing import (
    MAX_INPUT_BYTES,
    frame_follow_up,
    frame_operator_input,
    frame_restated_directions,
)
from teatree.agents.live_receipt import (
    ControlOutcome,
    ControlReceipt,
    DeliveryChannel,
    LiveReceipts,
    RejectCode,
    SteerRejectedError,
)
from teatree.agents.live_task import LiveTask, SessionFacts
from teatree.utils.command_digest import direction_with_id
from teatree.utils.os_login import os_login

logger = logging.getLogger(__name__)

LiveFence = live_task.LiveFence
PeerIdentity = live_task.PeerIdentity

MAX_PENDING_INPUTS = 4
MAX_RECEIPTS = 256
DEFAULT_STEER_WAIT_SECONDS = 60.0
MAX_STEER_WAIT_SECONDS = 900.0
_DRAIN_SECONDS = 5.0
_RESTATE_WAIT_SECONDS = 5.0
#: A pause's text names who asked for it: ``pause by <who>``; a bare ``pause`` names nobody.
PAUSE_BY_PREFIX = "pause by "
#: The name a pause the coordinator's own run asked for carries.
COORDINATOR_PAUSER = "the factory's Slack coordinator"


class ReserveDirection(Protocol):
    async def __call__(self, text: str, command_id: str, kind: str, *, queued: bool) -> ControlReceipt | None: ...


type KeepDirection = Callable[[str, str, str], Awaitable[None]]


def pause_text(by: str) -> str:
    """The text a pause carries, naming *by*: the person, agent or run that asked for it."""
    return f"{PAUSE_BY_PREFIX}{by.strip()}" if by.strip() else "pause"


def shell_operator() -> str:
    """Who runs a pause from a shell without naming themselves: the login and the host, read from the process."""
    return f"{os_login()} at a shell on {socket.gethostname()}"


def pause_requester(text: str) -> str:
    """Who a pause's *text* names, ``""`` when it names nobody."""
    return text.removeprefix(PAUSE_BY_PREFIX).strip() if text.startswith(PAUSE_BY_PREFIX) else ""


@runtime_checkable
class SteerableSession(Protocol):
    """A session that can take input into its CURRENT turn at its next safe boundary.

    ``steer`` returns once the harness accepted the input, raises :class:`SteerRejectedError`
    otherwise, and never starts a turn. Every pending input resolves when the session closes.
    """

    async def steer(self, text: str, *, input_id: str, wait: float) -> None: ...


@runtime_checkable
class OperatorInputSession(Protocol):
    """A session that carries an operator's input as a user-role message, apart from where peer messages land."""

    async def operator_input(self, text: str, *, input_id: str, wait: float) -> DeliveryChannel: ...


class InterruptibleSession(Protocol):
    async def interrupt(self) -> None: ...


@runtime_checkable
class FollowUpSession(Protocol):
    async def follow_up(self, prompt: str) -> None: ...


class StreamFacts(Protocol):
    """What the driver's stream capture already knows; read, never queried from the model."""

    tool_calls: int
    context_tokens: int | None
    compactions: int
    last_event_at: float | None

    @property
    def open_tool(self) -> tuple[str, float] | None: ...

    @property
    def result_message(self) -> object: ...


#: The command id of a turn no owner message started (a peer's message, a background report): it answers none.
UNASKED_TURN = "unasked"


@dataclass(frozen=True, slots=True)
class FollowUp:
    prompt: str
    wait: float
    started: asyncio.Future[Exception | None]
    command_id: str = ""


class LiveSessionController:
    """The one command owner of a live session: admission, idempotency and its receipts.

    Every method that touches the session runs on the session's own event loop.
    """

    def __init__(
        self,
        task: LiveTask,
        capture: StreamFacts,
        claim_live: Callable[[], Awaitable[bool]] | None = None,
        *,
        queues_next_turn: bool = False,
    ) -> None:
        """*queues_next_turn*: a follow-up that reaches a busy session waits as its next turn instead of a refusal."""
        self.task = task
        self._capture = capture
        self._session: InterruptibleSession | None = None
        self._closed = False
        self._started = monotonic()
        self._receipts = LiveReceipts(task.pk, resident=queues_next_turn, capacity=MAX_RECEIPTS)
        self._in_flight: set[asyncio.Future[ControlReceipt]] = set()
        self._pushing = 0
        self._pushes_done = asyncio.Event()
        self._pushes_done.set()
        self._idle: asyncio.Future[FollowUp | None] | None = None
        self._starting: FollowUp | None = None
        self._follow_up_active = False
        self._turn_running = True
        self._paused = False
        self._paused_by = ""
        self._directions: list[str] = []
        self._reserve: ReserveDirection | None = None
        self._keep: KeepDirection | None = None
        self._restated = 0
        self._claim_live = claim_live
        self._queues_next_turn = queues_next_turn
        self._next_turns: deque[tuple[str, str, str]] = deque()

    def bind(self, session: InterruptibleSession) -> None:
        self._session = session

    def adopt_directions(self, given: Sequence[str], *, keep: KeepDirection, reserve: ReserveDirection) -> None:
        """Restate what earlier runs of this task were told after a compaction too, and keep each new direction."""
        self._directions = [*given, *self._directions]
        self._reserve = reserve
        self._keep = keep

    def close(self) -> None:
        self._closed = True
        self._claim_live = None
        if self._idle is not None and not self._idle.done():
            self._idle.set_result(None)
        self._idle = None
        if self._starting is not None and not self._starting.started.done():
            self._starting.started.set_result(RuntimeError("session closed during follow-up start"))

    async def interrupt(self) -> None:
        """Refuse new commands, then stop the running turn."""
        self.close()
        if self._session is not None and self._turn_running:
            await self._session.interrupt()

    @property
    def paused(self) -> bool:
        return self._paused

    @property
    def paused_by(self) -> str:
        """Who the pause that stopped this run names; ``""`` when no pause or nobody was named."""
        return self._paused_by if self._paused else ""

    async def pause(self, text: str, *, command_id: str) -> ControlReceipt:
        if (prior := await self._receipts.prior(command_id, text, "pause")) is not None:
            return prior
        if self._closed or not self._turn_running:
            return ControlReceipt.rejected(command_id, self.task.pk, RejectCode.TURN_ENDED)
        settled = self._receipts.open(command_id, text, "pause")
        self._paused = True
        self._paused_by = pause_requester(text)
        try:
            await self.interrupt()
            receipt = ControlReceipt(
                command_id,
                self.task.pk,
                ControlOutcome.PAUSED,
                accepted_at=datetime.now(UTC).isoformat(timespec="seconds"),
            )
        except asyncio.CancelledError:
            settled.set_result(ControlReceipt(command_id, self.task.pk, ControlOutcome.UNKNOWN_DELIVERY))
            raise
        except Exception:
            self._paused = False
            logger.warning("Task %s: pause failed", self.task.pk, exc_info=True)
            receipt = ControlReceipt(command_id, self.task.pk, ControlOutcome.UNKNOWN_DELIVERY)
        settled.set_result(receipt)
        return receipt

    @property
    def idle(self) -> bool:
        return self._idle is not None and not self._closed

    def begin_idle(self) -> asyncio.Future[FollowUp | None]:
        self._turn_running = False
        self._follow_up_active = False
        window = self._idle = asyncio.get_running_loop().create_future()
        self._retire_if_idle()
        return window

    def _retire_if_idle(self) -> None:
        if self._receipts.retire_when_idle and self.idle and not self._next_turns:
            self.close()

    async def start_queued_turn(self) -> None:
        """Start the first follow-up queued while the turn ran, once the task claim still holds."""
        if not self._next_turns or not self.idle:
            return
        try:
            holds = self._claim_live is None or await self._claim_live()
        except Exception:
            logger.warning("Task %s: the claim behind a queued turn could not be verified", self.task.pk, exc_info=True)
            holds = False
        if not holds:
            self.close()
            return
        text, framed, command_id = self._next_turns.popleft()
        if self._start_turn(framed, DEFAULT_STEER_WAIT_SECONDS, command_id) is not None:
            self._directions.append(direction_with_id(text, command_id))

    async def wait_idle(self, window: asyncio.Future[FollowUp | None], seconds: float | None) -> FollowUp | None:
        done, _ = await asyncio.wait({window}, timeout=seconds)
        if self._idle is window:
            self._idle = None
        return window.result() if done else None

    @property
    def steerable(self) -> bool:
        return not self._closed and not self.idle and isinstance(self._session, SteerableSession)

    @property
    def state(self) -> str:
        if self._closed:
            return "closed"
        if self.idle:
            return "idle"
        if self._turn_running and self._follow_up_active:
            return "busy"
        if self._capture.result_message is not None:
            return "finishing"
        return "busy" if self._capture.last_event_at is not None else "starting"

    def facts(self) -> SessionFacts:
        now = monotonic()
        open_tool = self._capture.open_tool
        last_event = self._capture.last_event_at
        return {
            "task": self.task.pk,
            "ticket": self.task.ticket,
            "phase": self.task.phase,
            "harness": self.task.harness,
            "model": self.task.model,
            "state": self.state,
            "steerable": self.steerable,
            "pending_inputs": len(self._in_flight) + self._pushing + len(self._next_turns),
            "elapsed_seconds": round(now - self._started, 1),
            "tool_calls": self._capture.tool_calls,
            "open_tool": open_tool[0] if open_tool else None,
            "open_tool_seconds": round(now - open_tool[1], 1) if open_tool else None,
            "last_event_age_seconds": round(now - last_event, 1) if last_event is not None else None,
            "context_tokens": self._capture.context_tokens,
            "attempt": self.task.fence.attempt,
            "generation": self.task.fence.generation,
        }

    def known_receipt(self, command_id: str, text: str, kind: str = "steer") -> ControlReceipt | None:
        """The settled receipt of an earlier identical command, or the refusal of a reused id."""
        return self._receipts.known(command_id, text, kind)

    async def steer(self, text: str, *, command_id: str, wait: float) -> ControlReceipt:
        if self._receipts.needs_new_turn(command_id):
            return await self.follow_up(text, command_id=command_id, wait=wait)
        if (prior := await self._receipts.prior(command_id, text, "steer")) is not None:
            return prior
        refusal = self._admission_refusal(text)
        if refusal is not None:
            return self._remember(text, ControlReceipt.rejected(command_id, self.task.pk, refusal))
        settled = self._receipts.open(command_id, text, "steer")
        self._in_flight.add(settled)
        unknown = ControlReceipt(command_id, self.task.pk, ControlOutcome.UNKNOWN_DELIVERY)
        try:
            prior = await self._reserve(text, command_id, "steer", queued=False) if self._reserve else None
            if prior is not None:
                receipt = prior
            else:
                if refusal := self._session_refusal():
                    receipt = ControlReceipt.rejected(command_id, self.task.pk, refusal)
                else:
                    receipt = await self._deliver(
                        frame_operator_input(text, command_id), command_id, wait, operator=True
                    )
                await self._keep_with_task(text, receipt)
        except asyncio.CancelledError:
            settled.set_result(unknown)
            raise
        except Exception:
            logger.warning("Task %s: delivery of command %s failed mid-flight", self.task.pk, command_id, exc_info=True)
            receipt = unknown
        finally:
            self._in_flight.discard(settled)
        self._remember(text, receipt)
        settled.set_result(receipt)
        return receipt

    async def _keep_with_task(self, text: str, receipt: ControlReceipt) -> None:
        if self._keep is None:
            return
        await self._keep(text, receipt.command_id, receipt.outcome)

    def _remember(self, text: str, receipt: ControlReceipt) -> ControlReceipt:
        if receipt.outcome in {ControlOutcome.ACCEPTED_CURRENT_TURN, ControlOutcome.ACCEPTED_NEW_TURN}:
            self._directions.append(direction_with_id(text, receipt.command_id))
        elif receipt.outcome is ControlOutcome.REJECTED:
            self._receipts.refused(text, receipt)
            self._retire_if_idle()
        return receipt

    async def restate_after_compaction(self) -> None:
        """Put the accepted directions back in front of the model once per compaction the CLI reports."""
        compactions = self._capture.compactions
        if self._closed or self.idle or compactions <= self._restated:
            return
        self._restated = compactions
        if not self._directions:
            return
        command_id = f"compact:{self.task.fence.attempt}:{compactions}"
        framed = frame_restated_directions(self._directions)
        receipt = await self._deliver(framed, command_id, _RESTATE_WAIT_SECONDS, operator=True)
        if receipt.outcome is not ControlOutcome.ACCEPTED_CURRENT_TURN:
            logger.warning("Task %s: directions not restated after compaction: %s", self.task.pk, receipt.code)

    def _start_turn(self, prompt: str, wait: float, command_id: str = "") -> FollowUp | None:
        window = self._idle
        if window is None or window.done() or self._closed:
            return None
        follow_up = FollowUp(prompt, wait, asyncio.get_running_loop().create_future(), command_id)
        self._idle = None
        self._starting = follow_up
        self._turn_running = True
        self._follow_up_active = True
        window.set_result(follow_up)
        return follow_up

    async def _started_receipt(self, follow_up: FollowUp, command_id: str) -> ControlReceipt:
        error = await asyncio.shield(follow_up.started)
        if self._starting is follow_up:
            self._starting = None
        if isinstance(error, SteerRejectedError):
            self.close()
            return ControlReceipt.rejected(command_id, self.task.pk, error.code)
        if error is not None:
            self.close()
            return ControlReceipt(command_id, self.task.pk, ControlOutcome.UNKNOWN_DELIVERY)
        return ControlReceipt(
            command_id,
            self.task.pk,
            ControlOutcome.ACCEPTED_NEW_TURN,
            accepted_at=datetime.now(UTC).isoformat(timespec="seconds"),
            channel=DeliveryChannel.NEW_TURN,
        )

    async def follow_up(self, text: str, *, command_id: str, wait: float) -> ControlReceipt:
        if (prior := await self._receipts.prior(command_id, text, "follow_up")) is not None:
            self._retire_if_idle()
            return prior
        if refusal := self._follow_up_refusal(text):
            return self._remember(text, ControlReceipt.rejected(command_id, self.task.pk, refusal))
        if not self.idle and not self._queues_next_turn:
            return ControlReceipt.rejected(command_id, self.task.pk, RejectCode.NOT_IDLE)
        settled = self._receipts.open(command_id, text, "follow_up")
        self._in_flight.add(settled)
        try:
            queue = not self.idle and self._queues_next_turn
            prior = await self._reserve(text, command_id, "follow_up", queued=queue) if self._reserve else None
            if prior is not None:
                receipt = prior
            else:
                receipt = await self._follow_up_reserved(text, command_id, wait, queue=queue)
                await self._keep_with_task(text, receipt)
        except asyncio.CancelledError:
            settled.set_result(ControlReceipt(command_id, self.task.pk, ControlOutcome.UNKNOWN_DELIVERY))
            raise
        except Exception:
            logger.warning("Task %s: follow-up claim could not be verified", self.task.pk, exc_info=True)
            receipt = ControlReceipt(command_id, self.task.pk, ControlOutcome.UNKNOWN_DELIVERY)
        finally:
            self._in_flight.discard(settled)
        self._remember(text, receipt)
        settled.set_result(receipt)
        return receipt

    async def _follow_up_reserved(self, text: str, command_id: str, wait: float, *, queue: bool) -> ControlReceipt:
        if self._claim_live is not None and not await self._claim_live():
            self.close()
            return ControlReceipt.rejected(command_id, self.task.pk, RejectCode.STALE_COMMAND)
        if self._closed:
            return ControlReceipt.rejected(command_id, self.task.pk, RejectCode.SESSION_CLOSED)
        if not self.idle and queue:
            return self._queue_next_turn(text, command_id)
        turn = self._start_turn(frame_follow_up(text, command_id), wait, command_id)
        if turn is None:
            return ControlReceipt.rejected(command_id, self.task.pk, RejectCode.NOT_IDLE)
        return await self._started_receipt(turn, command_id)

    def _queue_next_turn(self, text: str, command_id: str) -> ControlReceipt:
        if not self._queues_next_turn:
            return ControlReceipt.rejected(command_id, self.task.pk, RejectCode.NOT_IDLE)
        if len(self._next_turns) >= MAX_PENDING_INPUTS:
            return ControlReceipt.rejected(command_id, self.task.pk, RejectCode.BACKPRESSURE)
        self._next_turns.append((text, frame_follow_up(text, command_id), command_id))
        accepted_at = datetime.now(UTC).isoformat(timespec="seconds")
        return ControlReceipt(
            command_id,
            self.task.pk,
            ControlOutcome.ACCEPTED_NEXT_TURN,
            accepted_at=accepted_at,
            channel=DeliveryChannel.NEW_TURN,
        )

    def _follow_up_refusal(self, text: str) -> RejectCode | None:
        if self._closed:
            return RejectCode.SESSION_CLOSED
        if not isinstance(self._session, FollowUpSession):
            return RejectCode.NOT_STEERABLE
        if len(text.encode()) > MAX_INPUT_BYTES:
            return RejectCode.TOO_LARGE
        if len(self._in_flight) >= MAX_PENDING_INPUTS or self._receipts.full:
            return RejectCode.BACKPRESSURE
        return None

    async def push(self, framed: str, *, command_id: str, wait: float) -> ControlReceipt:
        """Deliver a framed peer message; its sender's broker, not this controller, keeps the receipt."""
        refusal = self._session_refusal() or (RejectCode.BACKPRESSURE if self._pushing >= MAX_PENDING_INPUTS else None)
        if refusal is not None:
            return ControlReceipt.rejected(command_id, self.task.pk, refusal)
        if self.idle:
            return await self._push_idle(framed, command_id, wait)
        self._pushing += 1
        self._pushes_done.clear()
        try:
            return await self._deliver(framed, command_id, wait)
        except Exception:
            logger.warning("Task %s: peer message %s failed mid-flight", self.task.pk, command_id, exc_info=True)
            return ControlReceipt(command_id, self.task.pk, ControlOutcome.UNKNOWN_DELIVERY)
        finally:
            self._pushing -= 1
            if not self._pushing:
                self._pushes_done.set()

    async def _push_idle(self, framed: str, command_id: str, wait: float) -> ControlReceipt:
        if self._claim_live is not None:
            try:
                claim_holds = await self._claim_live()
            except Exception:
                logger.warning("Task %s: peer wake claim could not be verified", self.task.pk, exc_info=True)
                return ControlReceipt(command_id, self.task.pk, ControlOutcome.UNKNOWN_DELIVERY)
            if not claim_holds:
                self.close()
                return ControlReceipt.rejected(command_id, self.task.pk, RejectCode.STALE_COMMAND)
        if self._closed:
            return ControlReceipt.rejected(command_id, self.task.pk, RejectCode.SESSION_CLOSED)
        if not self.idle:
            return ControlReceipt.rejected(command_id, self.task.pk, RejectCode.NOT_IDLE)
        prompt = f"{framed}\nFinish with your complete result envelope as the last plain JSON object."
        follow_up = self._start_turn(prompt, wait, UNASKED_TURN)
        if follow_up is None:
            return ControlReceipt.rejected(command_id, self.task.pk, RejectCode.NOT_IDLE)
        return await self._started_receipt(follow_up, command_id)

    def _session_refusal(self) -> RejectCode | None:
        if self._closed:
            return RejectCode.SESSION_CLOSED
        if not isinstance(self._session, SteerableSession):
            return RejectCode.NOT_STEERABLE
        return None

    def _admission_refusal(self, text: str) -> RejectCode | None:
        if refusal := self._session_refusal():
            return refusal
        if len(text.encode()) > MAX_INPUT_BYTES:
            return RejectCode.TOO_LARGE
        if len(self._in_flight) >= MAX_PENDING_INPUTS or self._receipts.full:
            return RejectCode.BACKPRESSURE
        return None

    async def _deliver(self, framed: str, command_id: str, wait: float, *, operator: bool = False) -> ControlReceipt:
        session = self._session
        if not isinstance(session, SteerableSession):
            return ControlReceipt.rejected(command_id, self.task.pk, RejectCode.NOT_STEERABLE)
        channel: DeliveryChannel | None = None
        try:
            if operator and isinstance(session, OperatorInputSession):
                channel = await session.operator_input(framed, input_id=command_id, wait=wait)
            else:
                await session.steer(framed, input_id=command_id, wait=wait)
        except SteerRejectedError as exc:
            return ControlReceipt.rejected(command_id, self.task.pk, exc.code)
        accepted_at = datetime.now(UTC).isoformat(timespec="seconds")
        return ControlReceipt(
            command_id, self.task.pk, ControlOutcome.ACCEPTED_CURRENT_TURN, accepted_at=accepted_at, channel=channel
        )

    async def drain(self) -> None:
        """Give in-flight commands a bounded moment to settle once their session has resolved them."""
        if self._in_flight:
            await asyncio.wait(set(self._in_flight), timeout=_DRAIN_SECONDS)
        if self._pushing:
            with suppress(TimeoutError):
                await asyncio.wait_for(self._pushes_done.wait(), timeout=_DRAIN_SECONDS)

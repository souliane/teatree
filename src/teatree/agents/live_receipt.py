"""What a live session answers for one command: its outcome, its reject code, its delivery channel, its receipt.

A receipt records SESSION ACCEPTANCE — the harness took the input into the running turn — never model obedience.
"""

import asyncio
import logging
from dataclasses import dataclass
from enum import StrEnum
from typing import TypedDict

from teatree.utils.command_digest import command_digest as _digest

logger = logging.getLogger(__name__)

REFUSALS_BEFORE_RETIRING = 2


class ControlOutcome(StrEnum):
    ACCEPTED_CURRENT_TURN = "accepted_current_turn"
    ACCEPTED_NEW_TURN = "accepted_new_turn"
    ACCEPTED_NEXT_TURN = "accepted_next_turn"
    ACCEPTED_INBOX_READ = "accepted_inbox_read"
    PAUSED = "paused"
    REJECTED = "rejected"
    UNKNOWN_DELIVERY = "unknown_delivery"


class DeliveryChannel(StrEnum):
    """How an accepted input reached the model: never inside a tool result for an operator's input."""

    TURN_END = "turn_end"
    USER_TURN = "user_turn"
    NEW_TURN = "new_turn"


class RejectCode(StrEnum):
    TURN_ENDED = "turn_ended"
    NOT_IDLE = "not_idle"
    NOT_ACCEPTED_IN_TIME = "not_accepted_in_time"
    NOT_STEERABLE = "not_steerable"
    TOO_LARGE = "too_large"
    DUPLICATE_MISMATCH = "duplicate_mismatch"
    BACKPRESSURE = "backpressure"
    SESSION_CLOSED = "session_closed"
    UNKNOWN_SESSION = "unknown_session"
    PERMISSION_DENIED = "permission_denied"
    DROPPED_UNREAD = "dropped_unread"
    RECIPIENT_CANNOT_RECEIVE = "recipient_cannot_receive"
    STALE_COMMAND = "stale_command"


class SteerRejectedError(Exception):
    def __init__(self, code: RejectCode) -> None:
        super().__init__(code.value)
        self.code = code


class ReceiptPayload(TypedDict):
    command_id: str
    task: int
    outcome: str
    code: str | None
    mode: str
    accepted_at: str | None
    channel: str | None


@dataclass(frozen=True, slots=True)
class ControlReceipt:
    command_id: str
    task: int
    outcome: ControlOutcome
    code: RejectCode | None = None
    accepted_at: str | None = None
    channel: DeliveryChannel | None = None

    @classmethod
    def rejected(cls, command_id: str, task: int, code: RejectCode) -> "ControlReceipt":
        return cls(command_id, task, ControlOutcome.REJECTED, code)

    def as_payload(self) -> ReceiptPayload:
        return {
            "command_id": self.command_id,
            "task": self.task,
            "outcome": self.outcome.value,
            "code": self.code.value if self.code else None,
            "mode": "active",
            "accepted_at": self.accepted_at,
            "channel": self.channel.value if self.channel else None,
        }


@dataclass(slots=True)
class _Refused:
    digest: str
    times: int = 1


class LiveReceipts:
    """One session's command identities and the handoffs it owes a fresh turn after a definite refusal."""

    def __init__(self, task: int, *, resident: bool, capacity: int) -> None:
        self.task = task
        self.resident = resident
        self.capacity = capacity
        self.retire_when_idle = False
        self._entries: dict[str, tuple[str, asyncio.Future[ControlReceipt]]] = {}
        self._refused: dict[str, _Refused] = {}

    @staticmethod
    def reused_for_another_input(command_id: str, task: int) -> ControlReceipt:
        return ControlReceipt.rejected(command_id, task, RejectCode.DUPLICATE_MISMATCH)

    @property
    def full(self) -> bool:
        return len(self._entries) >= self.capacity

    def needs_new_turn(self, command_id: str) -> bool:
        return command_id in self._refused

    def open(self, command_id: str, text: str, kind: str) -> asyncio.Future[ControlReceipt]:
        settled: asyncio.Future[ControlReceipt] = asyncio.get_running_loop().create_future()
        self._entries[command_id] = (_digest(text, kind), settled)
        return settled

    def refused(self, text: str, receipt: ControlReceipt) -> None:
        if not self.resident or not receipt.command_id.startswith("slack:"):
            return
        if (refused := self._refused.get(receipt.command_id)) is not None:
            refused.times += 1
        else:
            if len(self._refused) >= self.capacity:
                del self._refused[next(iter(self._refused))]
            refused = self._refused[receipt.command_id] = _Refused(_digest(text, "follow_up"))
        if refused.times >= REFUSALS_BEFORE_RETIRING and not self.retire_when_idle:
            self.retire_when_idle = True
            logger.warning(
                "Task %s refused Slack command %s %d times, the last for %s: it retires at its next idle moment",
                self.task,
                receipt.command_id,
                refused.times,
                receipt.code,
            )

    async def prior(self, command_id: str, text: str, kind: str) -> ControlReceipt | None:
        entry = self._entries.get(command_id)
        if kind == "follow_up" and (previous := self._refused.get(command_id)) is not None:
            unaccepted = entry is None or (entry[1].done() and entry[1].result().outcome is ControlOutcome.REJECTED)
            if unaccepted:
                if previous.digest != _digest(text, kind):
                    mismatch = self.reused_for_another_input(command_id, self.task)
                    self.refused(text, mismatch)
                    return mismatch
                self._entries.pop(command_id, None)
                return None
        match = self._match(command_id, text, kind)
        return await asyncio.shield(match) if isinstance(match, asyncio.Future) else match

    def known(self, command_id: str, text: str, kind: str) -> ControlReceipt | None:
        match = self._match(command_id, text, kind)
        if isinstance(match, asyncio.Future):
            return match.result() if match.done() else None
        return match

    def _match(self, command_id: str, text: str, kind: str) -> ControlReceipt | asyncio.Future[ControlReceipt] | None:
        if (entry := self._entries.get(command_id)) is None:
            return None
        digest, settled = entry
        if kind == "steer" and self.needs_new_turn(command_id) and digest == _digest(text, "follow_up"):
            return settled
        if digest != _digest(text, kind):
            return self.reused_for_another_input(command_id, self.task)
        return settled

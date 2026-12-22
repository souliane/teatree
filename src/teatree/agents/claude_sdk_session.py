"""The ``claude_sdk`` session: the SDK client plus input delivered at TeaTree-owned hook boundaries.

Input reaches the CURRENT turn only, so steering can never start a turn of its own (CLI 2.1.284 contract,
``tests/fixtures/claude_cli/2.1.284-live-control.json``). An operator's input waits for the ``Stop`` block,
whose feedback is a user-role message; a main-thread ``PostToolUse`` ``additionalContext`` lands inside the
tool result, which a run rightly reads as information, so only a peer's message is delivered there.
"""

import asyncio
import logging
from collections import deque
from collections.abc import AsyncIterator, Mapping
from contextlib import suppress
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

from claude_agent_sdk import AssistantMessage, CLIConnectionError, HookMatcher, ResultMessage
from claude_agent_sdk.types import (
    HookCallback,
    HookContext,
    HookEvent,
    HookJSONOutput,
    PostToolUseHookInput,
    StopHookInput,
)

from teatree.agents.live_control import MAX_PENDING_INPUTS, DeliveryChannel, RejectCode, SteerRejectedError
from teatree.agents.runner_failure_taxonomy import is_refused_resume

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from teatree.agents.harness import HarnessSession


@dataclass(slots=True)
class _PendingInput:
    text: str
    accepted: asyncio.Future[None]


class LiveInputQueue:
    """Inputs waiting for the running turn's boundary: a peer's at the next tool result, an operator's at its Stop.

    An input is delivered once or withdrawn: a consumer only takes inputs whose future is still
    open, and withdrawal settles the future, both on the session's own loop.
    """

    def __init__(self) -> None:
        self._pending: deque[_PendingInput] = deque()
        self._operator: deque[_PendingInput] = deque()
        self._ended: RejectCode | None = None

    def hooks_merged_into(
        self, hooks: Mapping[HookEvent, list[HookMatcher]] | None
    ) -> dict[HookEvent, list[HookMatcher]]:
        merged = dict(hooks or {})
        for event, callback in (("PostToolUse", self._post_tool_use), ("Stop", self._stop)):
            merged[event] = [*merged.get(event, []), HookMatcher(hooks=[cast("HookCallback", callback)])]
        return merged

    async def submit(self, text: str, *, wait: float) -> None:
        if self._ended is not None:
            raise SteerRejectedError(self._ended)
        item = _PendingInput(text, asyncio.get_running_loop().create_future())
        self._pending.append(item)
        try:
            await asyncio.wait({item.accepted}, timeout=wait)
        finally:
            if not item.accepted.done():
                item.accepted.cancel()
            with suppress(ValueError):
                self._pending.remove(item)
        if item.accepted.cancelled():
            raise SteerRejectedError(RejectCode.NOT_ACCEPTED_IN_TIME)
        item.accepted.result()

    async def hold_for_turn_end(self, text: str, *, wait: float) -> None:
        """Wait up to *wait* for the turn's ``Stop`` to deliver *text*; past it the input stays held for it."""
        if self._ended is not None:
            raise SteerRejectedError(self._ended)
        if len(self._operator) >= MAX_PENDING_INPUTS:
            raise SteerRejectedError(RejectCode.BACKPRESSURE)
        item = _PendingInput(text, asyncio.get_running_loop().create_future())
        self._operator.append(item)
        await asyncio.wait({item.accepted}, timeout=wait)
        if item.accepted.done():
            item.accepted.result()

    def end(self, code: RejectCode) -> None:
        """Refuse every input still waiting, and every later one, with *code*."""
        if self._ended is None:
            self._ended = code
        while self._pending:
            item = self._pending.popleft()
            if not item.accepted.done():
                item.accepted.set_exception(SteerRejectedError(code))
        if self._operator:
            logger.warning("%d operator input(s) were never delivered: %s", len(self._operator), code)
        while self._operator:
            item = self._operator.popleft()
            if not item.accepted.done():
                item.accepted.set_exception(SteerRejectedError(code))
                item.accepted.exception()

    def reopen(self) -> None:
        if self._ended == RejectCode.TURN_ENDED:
            self._ended = None

    def take(self) -> str:
        return self._take(self._pending)

    @staticmethod
    def _take(queue: deque[_PendingInput]) -> str:
        texts = []
        while queue:
            item = queue.popleft()
            if not item.accepted.done():
                item.accepted.set_result(None)
                texts.append(item.text)
        return "\n\n".join(texts)

    async def _post_tool_use(
        self, input_data: PostToolUseHookInput, tool_use_id: str | None, context: HookContext
    ) -> HookJSONOutput:
        del tool_use_id, context
        if input_data.get("agent_id"):
            return {}
        text = self.take()
        return {"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": text}} if text else {}

    async def _stop(self, input_data: StopHookInput, tool_use_id: str | None, context: HookContext) -> HookJSONOutput:
        del input_data, tool_use_id, context
        text = "\n\n".join(part for part in (self._take(self._operator), self.take()) if part)
        return {"decision": "block", "reason": text} if text else {}


class ClaudeSdkSession:
    """The SDK client as a :class:`~teatree.agents.live_control.SteerableSession`."""

    def __init__(self, client: "HarnessSession", inputs: LiveInputQueue) -> None:
        self._client = client
        self._inputs = inputs

    async def query(self, prompt: str) -> None:
        await self._client.query(prompt)

    async def follow_up(self, prompt: str) -> None:
        try:
            await self._client.query(prompt)
        except CLIConnectionError as exc:
            raise SteerRejectedError(RejectCode.SESSION_CLOSED) from exc
        self._inputs.reopen()

    async def receive_response(self) -> AsyncIterator[Any]:
        held_ack: ResultMessage | None = None
        answered = False
        while True:
            received = False
            async for message in self._client.receive_response():
                received = True
                if isinstance(message, AssistantMessage):
                    answered = True
                    held_ack = None
                if isinstance(message, ResultMessage):
                    if not answered and is_refused_resume(message):
                        held_ack = message
                        continue
                    self._inputs.end(RejectCode.TURN_ENDED)
                    yield message
                    return
                yield message
            if held_ack is None:
                return
            if not received:
                self._inputs.end(RejectCode.TURN_ENDED)
                yield held_ack
                return
            await asyncio.sleep(0)

    async def interrupt(self) -> None:
        await self._client.interrupt()

    async def steer(self, text: str, *, input_id: str, wait: float) -> None:
        del input_id
        await self._inputs.submit(text, wait=wait)

    async def operator_input(self, text: str, *, input_id: str, wait: float) -> DeliveryChannel:
        del input_id
        await self._inputs.hold_for_turn_end(text, wait=wait)
        return DeliveryChannel.TURN_END

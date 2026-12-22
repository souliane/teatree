"""One run's view of the worker's one MCP server: whom it calls as, and which tools it may see and call.

Both lanes use it, the in-process one (:mod:`teatree.mcp.in_process`) and the bridged CLI one
(:mod:`teatree.mcp.bridged`). The session travels in a context variable, so each run's requests resolve their own.
"""

from collections.abc import Callable, Generator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING

from asgiref.sync import sync_to_async
from mcp.types import Tool

from teatree.core.mcp_registration import COLLEAGUE_ARG, ServedWrites
from teatree.mcp.access import NO_CALLER, Caller, run_caller
from teatree.mcp.agent_mailbox import MAILBOX_TOOLS, MailboxClient

if TYPE_CHECKING:
    from teatree.mcp.server import TeatreeMcpServer


def _still_granted() -> bool:
    return True


class RunSession:
    def __init__(
        self,
        serve_flags: Sequence[str],
        task_id: int | None,
        *,
        still_granted: Callable[[], bool] = _still_granted,
        caller_of: Callable[..., Caller] = run_caller,
    ) -> None:
        self.flags = tuple(serve_flags)
        self._task_id = task_id
        self._still_granted = still_granted
        self._caller_of = caller_of

    @property
    def allowed_writes(self) -> frozenset[str] | None:
        """The write tools the run's serve flags leave it; ``None`` when they leave every one."""
        return ServedWrites.of(self.flags).allowed

    @property
    def served_writes(self) -> ServedWrites:
        return ServedWrites.of(self.flags)

    async def caller(self) -> Caller:
        """Whom this run calls as now: its lane's rule reads its own task on every call and listing."""
        colleague = COLLEAGUE_ARG in self.flags
        return await sync_to_async(self._caller_of, thread_sensitive=True)(self._task_id, colleague=colleague)

    async def listed(self, server: "TeatreeMcpServer") -> list[Tool]:
        caller = await self.caller()
        if caller is NO_CALLER or not self._still_granted():
            return []
        writes = self.served_writes
        tools = await server.tools_listed_to(
            caller,
            read_only=writes.allowed is not None,
            allowed_writes=writes.allowed or frozenset(),
            withheld_writes=writes.withheld,
        )
        if MailboxClient.from_env() is None:
            return [tool for tool in tools if tool.name not in MAILBOX_TOOLS]
        return tools

    async def refusal(self, server: "TeatreeMcpServer", name: str) -> str:
        """Why this run may not call *name*, empty when it may."""
        if not self._still_granted():
            return f"{name} refused: this run's grant is over."
        if name not in {tool.name for tool in await self.listed(server)}:
            return f"{name} is not a tool this run was given."
        return ""


_current: ContextVar[RunSession | None] = ContextVar("teatree_mcp_run_session", default=None)


def current_run_session() -> RunSession | None:
    return _current.get()


@contextmanager
def serving_run(session: RunSession) -> Generator[None]:
    token = _current.set(session)
    try:
        yield
    finally:
        _current.reset(token)

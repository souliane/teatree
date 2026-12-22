"""The agent sandbox a turn the worker starts runs in, and the seat such a turn holds outside a task run."""

from contextlib import AbstractContextManager, nullcontext
from typing import Protocol


class AgentSandbox(Protocol):
    def spawn_seat(self, wait_seconds: float) -> AbstractContextManager[None]: ...
    def sandboxed_options[O](self, options: O) -> O: ...
    def prompt_scratch(self) -> str | None: ...


def agent_sandbox() -> AgentSandbox | None:
    """The registered overlay's agent sandbox, or ``None`` where no overlay runs agents in one."""
    from teatree.core.overlay_loader import get_all_overlays

    return next((o.agent_sandbox for o in get_all_overlays().values() if o.agent_sandbox is not None), None)


def worker_turn_seat(wait_seconds: float) -> AbstractContextManager[None]:
    """The seat a turn the worker starts outside a task run holds; enter it BEFORE ``asyncio.run``.

    The child is started inside the turn's event loop, where the database refuses calls, so the seat is leased here
    and only read there. *wait_seconds* is the caller's own limit: a turn never waits for a seat longer than it may run.
    """
    sandbox = agent_sandbox()
    return nullcontext() if sandbox is None else sandbox.spawn_seat(wait_seconds)

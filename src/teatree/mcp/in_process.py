"""The teatree MCP tools for a run that executes in this process: one server per worker process, shared by every run.

The worker builds the server once (:class:`SharedServer`) and every run of it, in this process or bridged from a slot
(:mod:`teatree.mcp.bridged`), reaches that one object. What differs per run is its
:class:`~teatree.mcp.run_session.RunSession`: the caller its lane gives it, here one bound to the run's own task and
ticket, and the surface its serve flags grant. A refusal or a crash comes back as text the model can read, never as an
exception that ends the run. Each call leaves the audit row the network server leaves, under the run's caller.
"""

import contextvars
import threading
from collections.abc import Sequence
from typing import Any

from asgiref.sync import sync_to_async
from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError
from mcp.types import CallToolResult, TextContent, Tool

from teatree.agents.live_delivery import MAILBOX_ENV_NAMES
from teatree.mcp.access import Caller
from teatree.mcp.agent_mailbox import RunMailboxClient
from teatree.mcp.call_audit import CallerRefusedError
from teatree.mcp.run_session import RunSession, serving_run
from teatree.mcp.server import TeatreeMcpServer, build_server
from teatree.mcp.shared_server_seams import register_shared_server_seams
from teatree.utils.env import scoped_environ


class SharedServer:
    _lock = threading.Lock()
    _server: TeatreeMcpServer | None = None

    @classmethod
    def get(cls) -> TeatreeMcpServer:
        with cls._lock:
            if cls._server is None:
                # The first run to ask must not shape what every run is served: build it in a context of no run.
                cls._server = contextvars.Context().run(cls._build)
            return cls._server

    @staticmethod
    def _build() -> TeatreeMcpServer:
        register_shared_server_seams()
        return build_server(mailbox_client=RunMailboxClient())


class InProcessTeatreeMcp:
    def __init__(self, serve_flags: Sequence[str], task_id: int | None) -> None:
        self.session = RunSession(serve_flags, task_id)

    @staticmethod
    async def _served() -> TeatreeMcpServer:
        return await sync_to_async(SharedServer.get, thread_sensitive=True)()

    async def caller(self) -> Caller:
        return await self.session.caller()

    async def tools(self) -> list[Tool]:
        # This lane has its own inbox tools, and the process's environment names no mailbox of this run.
        with scoped_environ(remove=MAILBOX_ENV_NAMES):
            return await self.session.listed(await self._served())

    async def call(self, name: str, arguments: dict[str, Any]) -> object:
        server = await self._served()
        try:
            with scoped_environ(remove=MAILBOX_ENV_NAMES), serving_run(self.session):
                result = await server.call_tool(name, arguments)
        except (CallerRefusedError, ToolError, UnexpectedToolError) as exc:
            return {"error": str(exc)}
        if not isinstance(result, CallToolResult):
            return {"error": "the tool asked for input a headless run cannot give"}
        text = " ".join(block.text for block in result.content if isinstance(block, TextContent))
        if result.is_error:
            return {"error": text}
        return result.structured_content if result.structured_content is not None else text

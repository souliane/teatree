"""One CLI run's stdio, served from the worker's one MCP server instead of a server process of its own.

The slot hands the bridge its three descriptors; the bridge admits the run and calls :func:`serve_bridged_run` on the
connection's own thread. The run's environment, checkout and session live in that thread's context alone, so no other
run can see them, and the process's environment and working directory are never touched. The session ends when the
run closes its input, when the bridge connection drops, or when the bridge stops.
"""

import asyncio
import logging
import os
import socket
import threading
from collections.abc import AsyncIterator
from typing import IO, TYPE_CHECKING, cast

from asgiref.sync import ThreadSensitiveContext, sync_to_async
from mcp.server.stdio import stdio_server

from teatree.agents.live_delivery import MAILBOX_ENV_NAMES
from teatree.core.live_runs import standing_in
from teatree.mcp.access import bridged_run_caller
from teatree.mcp.agent_mailbox import MailboxClient
from teatree.mcp.in_process import SharedServer
from teatree.mcp.run_scope import BridgedRun
from teatree.mcp.run_session import RunSession, serving_run
from teatree.utils.env import scoped_environ
from teatree.utils.thread_db import close_thread_db_connections

if TYPE_CHECKING:
    import anyio

logger = logging.getLogger(__name__)

#: One JSON-RPC message is one line, and a review or a page write is far longer than asyncio's 64 KiB default.
MAX_MESSAGE_BYTES = 32 * 1024 * 1024
STOP_POLL_SECONDS = 0.1


async def _lines(reader: asyncio.StreamReader) -> AsyncIterator[str]:
    while line := await reader.readline():
        yield line.decode(errors="replace")


class _Sink:
    def __init__(self, writer: asyncio.StreamWriter) -> None:
        self._writer = writer

    async def write(self, text: str) -> None:
        self._writer.write(text.encode())

    async def flush(self) -> None:
        await self._writer.drain()


async def _open_pipes(
    stdin: IO[bytes], stdout: IO[bytes]
) -> tuple[AsyncIterator[str], _Sink, list[asyncio.BaseTransport]]:
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader(limit=MAX_MESSAGE_BYTES)
    reading, _ = await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), stdin)
    writing, protocol = await loop.connect_write_pipe(
        lambda: asyncio.StreamReaderProtocol(asyncio.StreamReader()), stdout
    )
    writer = asyncio.StreamWriter(writing, protocol, None, loop)
    return _lines(reader), _Sink(writer), [reading, writing]


async def _serve_messages(session: RunSession, lines: AsyncIterator[str], sink: _Sink) -> None:
    server = await sync_to_async(SharedServer.get, thread_sensitive=True)()
    stdin, stdout = cast("anyio.AsyncFile[str]", lines), cast("anyio.AsyncFile[str]", sink)
    # The SDK runs each request in the context of the task that read it, so the session is set before it starts.
    with serving_run(session):
        async with stdio_server(stdin=stdin, stdout=stdout) as (read_stream, write_stream):
            mailbox = MailboxClient.from_env() is not None
            await server.serve_run(read_stream, write_stream, session, mailbox=mailbox)


async def _peer_gone(conn: socket.socket) -> None:
    """Returns once the bridge connection drops; the slot sends nothing more on it, so any read ends the session."""
    await asyncio.get_running_loop().sock_recv(conn, 1)


async def _stopped(stop: threading.Event) -> None:
    while not await asyncio.to_thread(stop.wait, STOP_POLL_SECONDS):
        continue


async def _serve(
    run: BridgedRun, conn: socket.socket, stdin: IO[bytes], stdout: IO[bytes], stop: threading.Event
) -> None:
    session = RunSession(run.serve_flags, run.task_id, still_granted=run.still_granted, caller_of=bridged_run_caller)
    lines, sink, transports = await _open_pipes(stdin, stdout)
    conn.settimeout(0.0)
    # The run's tools get a sync thread of their own, so one run's slow call never holds another's.
    async with ThreadSensitiveContext():
        serving = asyncio.create_task(_serve_messages(session, lines, sink))
        endings = [asyncio.create_task(_peer_gone(conn)), asyncio.create_task(_stopped(stop))]
        try:
            done, _pending = await asyncio.wait({serving, *endings}, return_when=asyncio.FIRST_COMPLETED)
            if serving in done:
                serving.result()
        finally:
            for task in (serving, *endings):
                task.cancel()
            await asyncio.gather(serving, *endings, return_exceptions=True)
            for transport in transports:
                transport.close()
            await sync_to_async(close_thread_db_connections, thread_sensitive=True)()


def serve_bridged_run(run: BridgedRun, conn: socket.socket, fds: list[int], stop: threading.Event) -> int:
    """Serve *run* until its session ends and return its exit status; takes over *fds*."""
    stdin_fd, stdout_fd, stderr_fd = fds
    environment = {name: value for name, value in run.environment.items() if name not in MAILBOX_ENV_NAMES}
    with (
        os.fdopen(stderr_fd, "w", encoding="utf-8", errors="replace") as errors,
        scoped_environ(run.mailbox, base=environment, directory=run.checkout),
        standing_in(run.checkout, task_id=run.task_id),
    ):
        try:
            asyncio.run(_serve(run, conn, _pipe(stdin_fd, "rb"), _pipe(stdout_fd, "wb"), stop))
        except Exception as exc:
            logger.exception("the MCP session of task %s failed", run.task_id)
            errors.write(f"the teatree MCP session failed: {type(exc).__name__}\n")
            return 1
        finally:
            conn.settimeout(None)
    return 0


def _pipe(descriptor: int, mode: str) -> IO[bytes]:
    return cast("IO[bytes]", os.fdopen(descriptor, mode, buffering=0))

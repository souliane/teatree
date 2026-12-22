"""A coordinator preloads its ticket without leaving a connection on the reading worker."""

import asyncio
from collections.abc import Callable
from typing import Any
from unittest.mock import patch

import pytest
from claude_agent_sdk import ClaudeAgentOptions
from django.db import connection
from django.test import TransactionTestCase

from teatree.agents import runner_heartbeat
from teatree.agents.runner_heartbeat import HeartbeatRuntime, drive_with_heartbeat
from teatree.agents.runner_watchdog import LoopWatchdog
from teatree.core.models import Task, Ticket
from teatree.utils.thread_db import close_thread_db_connections
from tests.factories import TicketFactory
from tests.teatree_agents._sdk_fake import InterruptibleSession, OneSessionHarness


class _PreloadObservedError(Exception):
    pass


class TestTheCoordinatorClosesTheReadingWorkersConnection(TransactionTestCase):
    def _after_preload(self, task: Task, expected: type[Exception]) -> list[bool]:
        open_handles: list[bool] = []
        to_thread = asyncio.to_thread

        async def observe(read: Callable[..., Any], *args: Any, **kwargs: Any) -> None:
            def read_on_worker() -> None:
                try:
                    read(*args, **kwargs)
                finally:
                    open_handles.append(connection.connection is not None)
                    close_thread_db_connections()

            await to_thread(read_on_worker)
            raise _PreloadObservedError

        runtime = HeartbeatRuntime(
            watchdog=LoopWatchdog(max_runtime_seconds=5),
            heartbeat_interval=0.01,
            renew_lease=lambda _task: None,
            drain_reason=lambda: "",
        )
        with (
            patch.object(runner_heartbeat, "_first_overlay_hook", return_value=None),
            patch.object(runner_heartbeat.asyncio, "to_thread", observe),
            pytest.raises(expected),
        ):
            asyncio.run(
                drive_with_heartbeat(
                    task,
                    "p",
                    ClaudeAgentOptions(),
                    OneSessionHarness(InterruptibleSession([], session_id="preload-test-session")),
                    runtime=runtime,
                )
            )
        return open_handles

    def test_an_uncached_ticket_is_cached_and_its_reading_worker_is_closed(self) -> None:
        ticket = TicketFactory()
        task = Task(ticket_id=ticket.pk, phase="coordinating")

        assert self._after_preload(task, _PreloadObservedError) == [False]
        assert task._state.fields_cache["ticket"].pk == ticket.pk

    def test_a_failed_ticket_read_closes_the_worker_and_preserves_the_error(self) -> None:
        task = Task(ticket_id=999_999_999, phase="coordinating")

        assert self._after_preload(task, Ticket.DoesNotExist) == [False]

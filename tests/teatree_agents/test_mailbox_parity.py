"""Every harness and route a task runs on gets the same mailbox: the same tools, and send, inbox and wait that work.

A task is bound by ``bound_task_mailbox``; a Claude CLI child reads its identity through the teatree MCP server,
a pydantic_ai run through its native toolset. The route (subscription, API key, Vertex) only changes the credential.
Both read the grant from the flags the dispatch launched teatree's server with, so a coordinating run gets its
admin asker's mailbox exactly as another phase gets its own.
"""

import asyncio
from collections.abc import Awaitable, Callable, Generator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

import pytest
import typer
from claude_agent_sdk import ClaudeAgentOptions
from typer.testing import CliRunner

from teatree.agents.coordinator_capabilities import serve_flags_for_task
from teatree.agents.harness_options import HarnessOptions
from teatree.agents.lane_b.mailbox import build_mailbox_toolset
from teatree.agents.live_binding import bound_task_mailbox
from teatree.agents.live_control import LiveTask
from teatree.agents.live_mailbox import LiveMailboxBroker
from teatree.agents.live_mailbox_client import MailboxClient
from teatree.cli.mcp import serve
from teatree.core.mcp_registration import EXPECTED_ARGS, EXPECTED_COMMAND
from teatree.core.modelkit.phases import COORDINATING_PHASE
from teatree.core.models import Session, Task, Ticket
from teatree.mcp.server import build_server
from tests.teatree_mcp._call_tool_result import structured

PHASES = ("coding", "planning", "reviewing", COORDINATING_PHASE)


@dataclass(frozen=True, slots=True)
class Route:
    harness: str
    credential: str


ROUTES = (
    Route("claude_sdk", "CLAUDE_CODE_OAUTH_TOKEN"),
    Route("claude_sdk", "ANTHROPIC_API_KEY"),
    Route("claude_vertex", "CLAUDE_CODE_USE_VERTEX"),
    Route("pydantic_ai", "OPENAI_API_KEY"),
)

type Call = Callable[[str, dict[str, object]], Awaitable[Any]]


@dataclass(frozen=True, slots=True)
class Surface:
    names: frozenset[str]
    call: Call


def _dispatched_task(phase: str) -> Task:
    ticket = Ticket.objects.create(overlay="t3-teatree")
    task = Task.objects.create(
        ticket=ticket, session=Session.objects.create(ticket=ticket, overlay="t3-teatree"), phase=phase
    )
    if phase == COORDINATING_PHASE:
        task.merge_slack_origin(slack_ts="1.0", asker_level="admin")
    return task


def _options(route: Route, task: Task) -> ClaudeAgentOptions:
    server = {"command": EXPECTED_COMMAND, "args": [*EXPECTED_ARGS, *serve_flags_for_task(task)]}
    return ClaudeAgentOptions(env={route.credential: "1"}, mcp_servers=cast("Any", {"teatree": server}))


def _served_build_kwargs(serve_flags: tuple[str, ...]) -> dict[str, Any]:
    app = typer.Typer()
    app.command()(serve)
    with (
        patch("teatree.cli.mcp.reap_orphaned_servers"),
        patch("teatree.cli.mcp.ensure_django"),
        patch("teatree.mcp.server.build_server") as cli_build,
    ):
        result = CliRunner().invoke(app, list(serve_flags))
    assert result.exit_code == 0, result.output
    return {name: cli_build.call_args.kwargs[name] for name in ("read_only", "allowed_writes")}


def _mcp_surface(options: ClaudeAgentOptions) -> Surface:
    launched = HarnessOptions.from_sdk_options(options)
    assert launched.mailbox is not None
    assert launched.mcp_serve_flags is not None
    with patch("teatree.mcp.server.get_all_overlays", return_value={}):
        server = build_server(**_served_build_kwargs(launched.mcp_serve_flags), mailbox_client=launched.mailbox)
    names = frozenset(tool.name for tool in asyncio.run(server.list_tools()) if tool.name.startswith("agent_mailbox_"))

    async def call(name: str, arguments: dict[str, object]) -> Any:
        return structured(await server.call_tool(name, arguments))

    return Surface(names, call)


def _native_surface(options: ClaudeAgentOptions) -> Surface:
    launched = HarnessOptions.from_sdk_options(options)
    assert launched.mailbox is not None
    assert launched.mcp_serve_flags is not None
    tools = build_mailbox_toolset(launched.mailbox, launched.mcp_serve_flags).tools

    async def call(name: str, arguments: dict[str, object]) -> Any:
        return await cast("Callable[..., Awaitable[Any]]", tools[name].function)(**arguments)

    return Surface(frozenset(name for name in tools if name.startswith("agent_mailbox_")), call)


@pytest.fixture
def broker(tmp_path: Path) -> Iterator[LiveMailboxBroker]:
    with LiveMailboxBroker(runtime_dir=tmp_path) as running:
        yield running


@contextmanager
def _bound(route: Route, phase: str, broker: LiveMailboxBroker) -> Generator[Surface]:
    task = _dispatched_task(phase)
    options = _options(route, task)
    live = LiveTask(pk=task.pk, ticket=task.ticket_id, phase=phase, harness=route.harness, model="m")
    with bound_task_mailbox(options, live, broker=broker) as identity:
        assert identity is not None
        yield (_native_surface if route.harness == "pydantic_ai" else _mcp_surface)(options)


@pytest.mark.django_db
class TestEveryRunGetsTheSameMailbox:
    @pytest.mark.parametrize("phase", PHASES)
    def test_every_harness_and_route_offers_the_same_mailbox_tools(self, broker: LiveMailboxBroker, phase: str) -> None:
        offered = {}
        for route in ROUTES:
            with _bound(route, phase, broker) as surface:
                offered[route] = surface.names

        assert len(set(offered.values())) == 1, offered
        assert {f"agent_mailbox_{name}" for name in ("self", "peers", "send", "inbox", "wait")} <= offered[ROUTES[0]]

    @pytest.mark.parametrize("phase", PHASES)
    @pytest.mark.parametrize("route", ROUTES, ids=lambda route: f"{route.harness}-{route.credential}")
    def test_send_inbox_and_wait(self, broker: LiveMailboxBroker, route: Route, phase: str) -> None:
        coordinator = broker.register(room="3", harness="claude_sdk", label="coordinator")
        peer = MailboxClient(coordinator.socket_path, coordinator.token)

        async def exchange(run: Surface) -> tuple[Any, Any, Any, Any, Any]:
            own = await run.call("agent_mailbox_self", {})
            sending = asyncio.create_task(
                run.call("agent_mailbox_send", {"to": coordinator.address, "text": "need a test database", "key": "k1"})
            )
            heard = await peer.wait(timeout_seconds=5)
            sent = await sending
            replying = asyncio.create_task(peer.send(own["address"], "use the shared one", "k2", timeout_seconds=5))
            waited = await run.call("agent_mailbox_wait", {"after_id": 0, "timeout_seconds": 5})
            replied = await replying
            inbox = await run.call("agent_mailbox_inbox", {"after_id": 0})
            return sent, heard, waited, replied, inbox

        with _bound(route, phase, broker) as run:
            sent, heard, waited, replied, inbox = asyncio.run(exchange(run))

        assert sent["outcome"] == "accepted_inbox_read"
        assert [message["text"] for message in heard["messages"]] == ["need a test database"]
        assert [message["text"] for message in waited["messages"]] == ["use the shared one"]
        assert replied["outcome"] == "accepted_inbox_read", replied
        assert inbox["next_cursor"] == waited["next_cursor"]

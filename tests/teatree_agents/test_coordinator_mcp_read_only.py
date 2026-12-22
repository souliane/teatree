# test-path: cross-cutting — the coordinating phase's tool grant, its MCP serve flags and the server's tools.
import asyncio
from unittest.mock import patch

import pytest

from teatree.agents.coordinator_capabilities import ADMIN_RUN, COLLEAGUE_RUN
from teatree.backends.types import Service
from teatree.core.mcp_registration import grants_write, serve_flags_for_phase
from teatree.core.modelkit.phase_tools import (
    ALL_TOOLS,
    MCP_WRITE,
    OWN_MESSAGE_WRITES,
    mcp_write_tool_granted,
    mcp_write_tools_for_phase,
    tools_for_phase,
)
from teatree.mcp.server import build_server

_MAILBOX_ENV = {"T3_AGENT_MAILBOX_SOCKET": "/tmp/missing.sock", "T3_AGENT_MAILBOX_TOKEN": "test-token"}
_COLLEAGUE_POSTS = frozenset({"review_post_comment", "review_post_comments", "review_request_post"})
_WRITE_PHASES = ("coding", "testing", "e2e", "debugging", "shipping", "architectural_review")


def test_a_colleagues_coordinator_launches_the_server_read_only_as_a_colleague() -> None:
    assert set(COLLEAGUE_RUN.mcp_serve_flags) == {"--read-only", "--colleague", "--allow-write", *OWN_MESSAGE_WRITES}


def test_an_admins_coordinator_launches_the_server_as_an_admin() -> None:
    assert ADMIN_RUN.mcp_serve_flags == ()


def test_the_coordinator_keeps_every_capability_tool_but_the_mcp_write_grant() -> None:
    assert tools_for_phase("coordinating") == ALL_TOOLS - {MCP_WRITE}


def test_the_coordinator_is_granted_no_colleague_facing_post() -> None:
    assert not _COLLEAGUE_POSTS & mcp_write_tools_for_phase("coordinating")


def test_the_server_a_colleagues_coordinator_launches_registers_no_write_even_with_a_forge_declared() -> None:
    with (
        patch.dict("os.environ", _MAILBOX_ENV),
        patch("teatree.mcp.server.get_all_overlays", return_value={}),
        patch("teatree.mcp.server._required_services", return_value=frozenset({Service.GITLAB})),
    ):
        server = build_server(read_only=True, allowed_writes=COLLEAGUE_RUN.mcp_writes or frozenset())
    tools = asyncio.run(server.list_tools())

    reads = {tool.name for tool in tools if tool.annotations and tool.annotations.read_only_hint}
    assert {tool.name for tool in tools} - reads == set()
    assert {"agent_mailbox_self", "agent_mailbox_peers"} <= reads


@pytest.mark.parametrize("tool", ["slack_delete", "slack_edit", "slack_unreact"])
def test_each_requesters_coordinator_reaches_the_shared_message_ownership_gate(tool: str) -> None:
    assert grants_write(ADMIN_RUN.mcp_serve_flags, tool)
    assert grants_write(COLLEAGUE_RUN.mcp_serve_flags, tool)
    assert [phase for phase in _WRITE_PHASES if grants_write(serve_flags_for_phase(phase), tool)] == []
    assert [phase for phase in _WRITE_PHASES if mcp_write_tool_granted(phase, tool)] == []

"""The tool list of the server ``t3 mcp serve --http`` really builds, with the registered overlay."""

import asyncio
import os
import re
from pathlib import Path
from unittest.mock import patch

import pytest
import typer
from django.test import TestCase
from mcp.server.mcpserver import MCPServer
from typer.testing import CliRunner

from teatree.backends.types import Service
from teatree.cli.mcp import serve
from teatree.mcp.access import Caller, CallerKind
from teatree.mcp.iap import AUDIENCE_ENV
from teatree.mcp.server import TeatreeMcpServer, build_server, declared_write_tool_seams
from teatree.types import AskerLevel

pytestmark = pytest.mark.usefixtures("factory_scene")

_app = typer.Typer()
_app.command()(serve)

#: The ticket and own-account writes the access table offers a colleague over HTTPS.
_COLLEAGUE_WRITES = frozenset(
    {
        "github_issue_note",
        "gitlab_issue_note",
        "pr_create",
        "question_answer",
        "review_approve",
        "slack_delete",
        "slack_edit",
        "slack_unreact",
        "secret_write",
    }
)
_COLLEAGUE = Caller("gitlab:bo", AskerLevel.COLLEAGUE, CallerKind.PERSON, "iap", over_network=True)
_ADMIN = Caller("gitlab:amy", AskerLevel.ADMIN, CallerKind.PERSON, "iap", over_network=True)
#: The seam behind a write that gives an approval, records gate evidence, or changes task state, a start or a setting.
_FACTORY_ONLY = re.compile(
    r"approve_start_once|bypass|recipe|'lifecycle'|Task\.|'tasks'|'questions', '(?!answer')|'workspace'|'config_setting'"
    r"|close_with_rationale"
)


def _names(server: MCPServer) -> set[str]:
    return {tool.name for tool in asyncio.run(server.list_tools())}


def _writes(server: MCPServer) -> set[str]:
    tools = asyncio.run(server.list_tools())
    return {tool.name for tool in tools if not (tool.annotations and tool.annotations.read_only_hint)}


def _served_over_http(*flags: str) -> TeatreeMcpServer:
    served: list[TeatreeMcpServer] = []
    with (
        patch.dict(os.environ, {AUDIENCE_ENV: "/projects/1/global/backendServices/2"}),
        patch("teatree.mcp.http_transport.serve_http", side_effect=lambda server, *_, **__: served.append(server)),
    ):
        result = CliRunner().invoke(_app, ["--http", "127.0.0.1:8765", *flags])
    assert result.exit_code == 0, result.output
    [server] = served
    return server


def _offered(server: TeatreeMcpServer, caller: Caller) -> set[str]:
    return {tool.name for tool in asyncio.run(server.tools_listed_to(caller))}


def _destructive(server: TeatreeMcpServer, caller: Caller) -> set[str]:
    tools = asyncio.run(server.tools_listed_to(caller))
    return {tool.name for tool in tools if tool.annotations and tool.annotations.destructive_hint}


def _factory_only(tools: set[str]) -> set[str]:
    seams = declared_write_tool_seams(frozenset(Service))
    return {name for name in tools if _FACTORY_ONLY.search(name) or _FACTORY_ONLY.search(seams[name])}


class TestTheNetworkToolList(TestCase):
    def test_registers_the_question_inbox_in_place_of_the_live_mailbox(self) -> None:
        local, network = build_server(), _served_over_http()
        mailbox = {name for name in _names(local) if name.startswith("agent_mailbox_")}

        assert _names(network) == (_names(local) - mailbox) | {"question_inbox"}

    def test_published_tool_ids_remain_callable_over_http(self) -> None:
        pin = Path(__file__).parents[1] / "fixtures" / "moved" / "network_mcp_tool_ids.txt"
        expected = set(pin.read_text(encoding="utf-8").splitlines())

        assert expected
        assert expected - _names(_served_over_http()) == set()

    def test_offers_an_admin_every_tool_it_registers(self) -> None:
        server = _served_over_http()

        assert _offered(server, _ADMIN) == _names(server)

    def test_offers_a_colleague_no_write_but_the_ones_on_a_ticket_they_asked_for(self) -> None:
        server = _served_over_http()

        assert {name for name, access in server.access.items() if access.colleague_over_network} == _COLLEAGUE_WRITES
        assert _offered(server, _COLLEAGUE) & _writes(server) == _COLLEAGUE_WRITES

    def test_keeps_approval_evidence_state_and_setting_writes_from_a_colleague_and_gives_them_to_an_admin(self) -> None:
        server = _served_over_http()

        assert _factory_only(_offered(server, _COLLEAGUE) & _writes(server)) == set()
        assert _factory_only(_offered(server, _ADMIN) & _writes(server)) >= {
            "config_setting_set",
            "gitlab_issue_close",
            "record_e2e_run",
            "task_complete",
            "task_create",
            "task_fail",
            "ticket_start",
            "ticket_visit_phase",
            "worktree_teardown",
        }

    def test_offers_a_colleague_only_the_requester_owned_message_changes_and_an_admin_all_the_destructive_tools(
        self,
    ) -> None:
        server = _served_over_http()

        assert _destructive(server, _COLLEAGUE) == {"slack_delete", "slack_edit", "slack_unreact"}
        assert _destructive(server, _ADMIN) >= {
            "gitlab_issue_close",
            "notion_archive",
            "notion_property_set",
            "notion_replace",
            "pr_merge",
            "slack_delete",
            "slack_edit",
            "slack_unreact",
            "task_fail",
            "worktree_teardown",
        }

    def test_the_read_only_flag_still_serves_the_reads_alone(self) -> None:
        server = _served_over_http("--read-only")

        assert "ticket_get" in _names(server)
        assert _writes(server) == set()

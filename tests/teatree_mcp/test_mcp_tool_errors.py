"""An MCP tool that crashes tells its caller which exception and why, on every tool.

mcp turns any exception that is not a ``ToolError`` into ``Error executing tool <name>`` and keeps the text on
the server, so an agent that hit a network failure or a locked database could not tell either from a bad call.
These tests drive the real server through ``call_tool``, with only the forge client and the database write faked.
"""

import asyncio
import inspect
import logging
from collections.abc import Callable
from typing import Any
from unittest.mock import patch

import httpx
import pytest
from asgiref.sync import async_to_sync
from django.db.utils import OperationalError
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError

from teatree.core.models import Ticket
from teatree.mcp import mcp_tool_errors
from teatree.mcp.server import build_server

pytestmark = pytest.mark.usefixtures("factory_scene")

UNREACHABLE = "[Errno 101] Network is unreachable"
REPO = "acme/widgets"
SECRET = "s3cr3t-value-0123456789"


class _CrashingForge:
    def __init__(self, message: str = UNREACHABLE) -> None:
        self.message = message

    def list_repo_open_issues(self, *, repo: str) -> list[dict[str, Any]]:
        del repo
        raise httpx.ConnectError(self.message)

    def current_user(self) -> str:
        return "factory.bot"


def _file_issue(forge: _CrashingForge) -> ToolError:
    with (
        patch("teatree.mcp.services_forge._forge_client", return_value=forge),
        pytest.raises(ToolError) as raised,
    ):
        async_to_sync(build_server().call_tool)("gitlab_issue_create", {"repo": REPO, "title": "t", "body": "b"})
    return raised.value


class TestACrashNamesItsCause:
    def test_a_network_failure_while_listing_the_backlog_names_the_exception_and_its_message(self) -> None:
        error = _file_issue(_CrashingForge())

        assert not isinstance(error, UnexpectedToolError)
        assert "ConnectError" in str(error)
        assert "Network is unreachable" in str(error)
        assert "gitlab_issue_create" in str(error)

    @pytest.mark.django_db
    def test_a_locked_database_on_a_write_tool_names_the_exception_and_its_message(self) -> None:
        ticket = Ticket.objects.create(issue_url=f"https://gitlab.com/{REPO}/-/issues/9", overlay="t3-teatree")

        with (
            patch.object(Ticket, "save", side_effect=OperationalError("canceling statement due to lock timeout")),
            pytest.raises(ToolError) as raised,
        ):
            async_to_sync(build_server().call_tool)(
                "task_create", {"ticket": ticket.pk, "phase": "coding", "reason": "go", "kind": "fix"}
            )

        assert "OperationalError" in str(raised.value)
        assert "canceling statement due to lock timeout" in str(raised.value)

    def test_the_server_log_keeps_the_traceback_at_error(self, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level(logging.ERROR, logger=mcp_tool_errors.logger.name):
            _file_issue(_CrashingForge())

        record = next(each for each in caplog.records if each.name == mcp_tool_errors.logger.name)
        assert "gitlab_issue_create" in record.getMessage()
        assert record.exc_info is not None
        assert record.exc_info[0] is httpx.ConnectError


class TestACrashLeaksNoCredential:
    @pytest.mark.parametrize(
        "message",
        [
            f"request failed: private_token={SECRET}",
            f"headers were PRIVATE-TOKEN: {SECRET}",
            f"rejected glpat-{SECRET} for the project",
            f"GET https://oauth2:{SECRET}@gitlab.com/api/v4/projects failed",
            f"Authorization: Bearer {SECRET}",
        ],
    )
    def test_a_credential_in_the_exception_message_does_not_reach_the_caller(self, message: str) -> None:
        error = _file_issue(_CrashingForge(message))

        assert SECRET not in str(error)
        assert "ConnectError" in str(error)


class TestACrashIsDescribedBounded:
    def test_an_exception_with_no_message_is_named_by_its_class_alone(self) -> None:
        assert mcp_tool_errors.describe(KeyError()) == "KeyError"

    def test_a_builtin_exception_is_named_bare_and_a_library_one_by_its_module(self) -> None:
        assert mcp_tool_errors.describe(ValueError("bad")) == "ValueError: bad"
        assert mcp_tool_errors.describe(httpx.ConnectError("down")) == "httpx.ConnectError: down"

    def test_a_long_message_is_cut(self) -> None:
        assert len(mcp_tool_errors.describe(RuntimeError("x" * 5000))) < 1100


class TestAnAnticipatedRefusalIsUntouched:
    def test_a_note_without_a_purpose_returns_the_text_it_always_returned(self) -> None:
        with (
            patch("teatree.mcp.services_forge._forge_client", return_value=_CrashingForge()),
            pytest.raises(ToolError) as raised,
        ):
            async_to_sync(build_server().call_tool)(
                "gitlab_issue_note",
                {"issue_url": f"https://gitlab.com/{REPO}/-/issues/1", "purpose": "", "body": "b"},
            )

        assert str(raised.value) == (
            "Error executing tool gitlab_issue_note: an issue note needs an explicit purpose — "
            "one of: requirement, change_request, scope_change, decision, status, evidence"
        )


class TestTheWrapperKeepsTheToolShape:
    def test_the_issue_create_input_schema_is_unchanged(self) -> None:
        tools = {tool.name: tool for tool in async_to_sync(build_server().list_tools)()}

        schema = tools["gitlab_issue_create"].input_schema

        assert set(schema["properties"]) == {"repo", "title", "body", "labels", "dedupe"}
        assert schema["required"] == ["repo", "title", "body"]

    @pytest.mark.parametrize("is_async", [False, True])
    def test_a_sync_handler_stays_sync_and_an_async_one_stays_async(self, *, is_async: bool) -> None:
        def sync_tool(value: int) -> int:
            message = f"disk {value} is full"
            raise OSError(message)

        async def async_tool(value: int) -> int:
            await asyncio.sleep(0)
            return sync_tool(value)

        handler: Callable[..., Any] = async_tool if is_async else sync_tool
        wrapped = mcp_tool_errors.surface_cause(handler, "disk")
        server = MCPServer("shape")
        server.add_tool(wrapped, name="disk")

        assert inspect.iscoroutinefunction(wrapped) is is_async

        with pytest.raises(ToolError) as raised:
            async_to_sync(server.call_tool)("disk", {"value": 3})

        assert "OSError: disk 3 is full" in str(raised.value)

    def test_every_tool_the_server_registers_passes_through_the_wrapper(self) -> None:
        wrapped: list[str] = []

        def record(handler: Callable[..., Any], name: str) -> Callable[..., Any]:
            wrapped.append(name)
            return handler

        with patch.object(mcp_tool_errors, "surface_cause", side_effect=record):
            server = build_server()

        registered = [tool.name for tool in async_to_sync(server.list_tools)()]
        assert len(registered) >= 73
        assert sorted(wrapped) == sorted(registered)

"""A crashing MCP tool answers with its exception class and message, not an opaque error."""

from collections.abc import Callable
from typing import Any
from unittest.mock import patch

import httpx
import pytest
from asgiref.sync import async_to_sync
from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError

from teatree.mcp.server import build_server

pytestmark = pytest.mark.usefixtures("factory_scene")


class _UnreachableForge:
    def list_repo_open_issues(self, *, repo: str) -> list[dict[str, Any]]:
        del repo
        message = "network is unreachable"
        raise httpx.ConnectError(message)

    def current_user(self) -> str:
        return "factory.bot"


def _crash_a_tool() -> ToolError:
    with (
        patch("teatree.mcp.services_forge._forge_client", return_value=_UnreachableForge()),
        pytest.raises(ToolError) as raised,
    ):
        async_to_sync(build_server().call_tool)(
            "gitlab_issue_create", {"repo": "acme/widgets", "title": "t", "body": "b"}
        )
    return raised.value


def _crash_a_constructor_tool() -> ToolError:
    with (
        patch("teatree.mcp.write_tools.run_command", side_effect=httpx.ConnectError("network is unreachable")),
        pytest.raises(ToolError) as raised,
    ):
        async_to_sync(build_server().call_tool)("record_e2e_run", {"ticket": "1"})
    return raised.value


@pytest.mark.parametrize("crash", [_crash_a_tool, _crash_a_constructor_tool])
def test_the_tool_answers_with_its_exception_class_and_message(crash: Callable[[], ToolError]) -> None:
    error = crash()

    assert not isinstance(error, UnexpectedToolError)
    assert "ConnectError: network is unreachable" in str(error)

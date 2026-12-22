"""``factory_figures`` over HTTPS: a colleague's bare ``tools/call`` gets the worker's published figures."""

import json
import os
import tempfile
from unittest import mock

import pytest
from asgiref.sync import async_to_sync
from django.utils import timezone

from teatree.core.factory_figures import FactoryFiguresJson, build_factory_figures
from teatree.core.models import FactoryFigures, McpCallAudit
from teatree.mcp.access import TOOL_ACCESS, ToolClass
from teatree.mcp.http_transport import MCP_PATH
from teatree.mcp.iap import ASSERTION_HEADER
from teatree.mcp.server import build_server
from tests.teatree_mcp.test_http_transport import _COLLEAGUE_EMAIL, _assertion, _HttpCase, _result, _rpc

GIB = 1024**3
_STATUS_LINE_HEADERS = {"content-type": "application/json", "accept": "application/json"}
_CALL = _rpc("tools/call", {"name": "factory_figures", "arguments": {}})


def _seen(value: float) -> dict[str, float | str | None]:
    return {"value": value, "source": "/proc/x", "age": 2.0, "scope": "host:abc", "danger": None}


def _publish(*, memory_total: float = 24.0) -> FactoryFiguresJson:
    now = timezone.now()
    inputs = {
        "memory.total": _seen(memory_total),
        "memory.available": _seen(memory_total / 2),
        "disk.total": _seen(500 * GIB),
        "disk.available": _seen(300 * GIB),
        "load": _seen(3.0),
        "cores": _seen(8),
    }
    status = {
        "ceiling": 6,
        "bound": 9,
        "occupied": 4,
        "reason": "",
        "inputs": inputs,
        "token_pressure": 0.0,
        "token_reason": "",
        "rank": "",
        "reserved_seats": 1,
        "holding": "",
    }
    figures = build_factory_figures(status, 7, now=now.timestamp(), worker="factory-worker")
    FactoryFigures.objects.publish("factory-worker", figures, now=now)
    return figures


class TestFactoryFiguresForAColleague(_HttpCase):
    def _call(self, email: str = _COLLEAGUE_EMAIL) -> dict:
        headers = {**_STATUS_LINE_HEADERS, ASSERTION_HEADER: _assertion(email)}
        response = self.exchange(("POST", MCP_PATH, _CALL, headers))[0]
        assert response.status_code == 200, response.text
        return _result(response)

    def test_a_bare_tools_call_with_the_status_line_s_headers_answers_the_published_figures(self) -> None:
        published = _publish()

        result = self._call()

        assert not result.get("isError"), result
        assert json.loads(result["content"][0]["text"]) == published
        assert result["structuredContent"] == published
        assert McpCallAudit.objects.get().tool == "factory_figures"

    def test_the_tool_is_listed_for_a_colleague_among_the_reads_open_to_anyone_signed_in(self) -> None:
        listed = self.post(_rpc("tools/list", {}), _assertion(_COLLEAGUE_EMAIL))

        assert "factory_figures" in {tool["name"] for tool in _result(listed)["tools"]}
        assert TOOL_ACCESS["factory_figures"].tool_class is ToolClass.READ_ANY

    def test_a_server_with_an_empty_home_and_no_slots_answers_the_workers_row_and_measures_nothing(self) -> None:
        _publish(memory_total=24.0)
        with (
            tempfile.TemporaryDirectory() as empty_home,
            mock.patch.dict(os.environ, {"HOME": empty_home, "T3_DATA_DIR": empty_home}),
            mock.patch("teatree.core.agent_admission.headless_admission_status", side_effect=AssertionError),
            mock.patch("teatree.core.agent_admission.read_capacity", side_effect=AssertionError),
        ):
            result = self._call()

        assert result["structuredContent"]["memory_total_gib"] == pytest.approx(24.0)

    def test_no_published_row_answers_every_figure_null_with_a_reason_not_an_error(self) -> None:
        result = self._call()

        figures = result["structuredContent"]
        assert not result.get("isError")
        assert figures["seats_total"] is None
        assert "no worker has published" in figures["unread"]["seats"]


class TestTheRepliesTheStatusLineTellsApart(_HttpCase):
    def _text(self, tool: str, email: str = _COLLEAGUE_EMAIL) -> str:
        body = _rpc("tools/call", {"name": tool, "arguments": {}})
        result = _result(
            self.exchange(("POST", MCP_PATH, body, {**_STATUS_LINE_HEADERS, ASSERTION_HEADER: _assertion(email)}))[0]
        )
        assert result["isError"] is True
        return result["content"][0]["text"]

    def test_a_tool_the_server_does_not_have_is_refused_for_having_no_access_entry(self) -> None:
        assert self._text("factory_figures_v2") == "factory_figures_v2 refused: it has no entry in the access table."

    def test_a_tool_that_crashes_is_an_execution_error_not_a_refusal(self) -> None:
        with mock.patch("teatree.mcp.read_tools.read_factory_figures", side_effect=RuntimeError("boom")):
            text = self._text("factory_figures")

        assert text == "Error executing tool factory_figures: RuntimeError: boom"


def test_the_tool_is_one_of_the_servers_read_tools() -> None:
    tools = {tool.name: tool for tool in async_to_sync(build_server().list_tools)()}

    assert tools["factory_figures"].annotations.read_only_hint

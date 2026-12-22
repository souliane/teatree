"""Tests for the MCPServer server wiring.

Registration is asserted on the live tool metadata; the call path is exercised
end to end through ``MCPServer.call_tool`` against the test DB. ``async_to_sync``
drives the async tool so the ``thread_sensitive`` ORM access runs on the test's
own thread and connection — the factory rows are visible under the normal
transactional ``django_db`` fixture, no committed-transaction dance needed.
"""

import asyncio
from collections.abc import Awaitable, Callable
from unittest.mock import patch

import pytest
from asgiref.sync import async_to_sync
from django.test import TestCase
from django.utils import timezone
from mcp import Client
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ResourceError, ToolError
from mcp.server.mcpserver.tools.base import Tool as RegisteredTool
from mcp.shared.exceptions import MCPError
from mcp.types import CallToolResult, TextContent, Tool, ToolAnnotations

from teatree.backends.types import Service
from teatree.core.factory.factory_signals import SIGNALS, VISIBILITY_SIGNALS
from teatree.core.modelkit.phase_tools import (
    _MCP_WRITE_TOOLS_BY_PHASE,
    MCP_WRITE,
    mcp_write_tools_for_phase,
    tools_for_phase,
)
from teatree.core.modelkit.phases import KNOWN_PHASES
from teatree.core.models import ForgeIngestCounter, Task
from teatree.core.overlay import McpTool, McpToolGroup
from teatree.core.overlays.connectors import ConnectorHooks
from teatree.mcp import mcp_tool_errors
from teatree.mcp.access import TOOL_ACCESS, ToolAccess, ToolClass
from teatree.mcp.server import (
    TeatreeMcpServer,
    ToolNameCollisionError,
    UnclassifiedToolError,
    _Instructions,
    _required_services,
    _Surface,
    build_server,
    declared_write_tool_seams,
)
from teatree.utils.run import redact_secrets
from tests._overlay_hooks import ServiceOverlay
from tests.factories import TaskFactory, TicketFactory
from tests.teatree_mcp._call_tool_result import payloads as _payloads

_READ_TOOLS = {
    "ticket_search",
    "ticket_get",
    "ticket_list",
    "worktree_status",
    "pr_for_ticket",
    "loop_stats",
    "factory_figures",
    "task_list",
    "question_list",
    "factory_signals",
    "factory_score",
    "telemetry_rows",
    "incoming_event_recent",
    "forge_ingest_metrics",
    "config_setting_get",
    "gate_status",
    "command_search",
    "review_request_check",
    "grant_list",
}

# The teatree-own write tools are always registered (they are not service-gated).
_WRITE_TOOLS = {
    "pr_create",
    "pr_merge",
    "ticket_start",
    "ticket_add_repos",
    "ticket_clear",
    "ticket_visit_phase",
    "record_e2e_run",
    "config_setting_set",
    "task_create",
    "task_complete",
    "task_fail",
    "notify_user",
    "question_answer",
    "question_reopen",
    "question_dismiss",
    "worktree_teardown",
    "review_post_comment",
    "review_post_comments",
    "review_approve",
    "review_request_post",
    "escalate",
    "coordinator_reply",
    "question_record",
    "ticket_transition",
    "notify_post",
    "pr_post_test_plan",
    "review_reply_to_discussion",
    "review_resolve_discussion",
}

_EXPECTED_TOOLS = _READ_TOOLS | _WRITE_TOOLS
_MAILBOX_TOOLS = {
    "agent_mailbox_self",
    "agent_mailbox_peers",
    "agent_mailbox_send",
    "agent_mailbox_inbox",
    "agent_mailbox_wait",
}

_ADMIN_ONLY = ToolAccess(ToolClass.ADMIN_ONLY)


def _raising(error: Exception) -> Callable[[], str]:
    def refuse() -> str:
        raise error

    return refuse


def _probe_server() -> MCPServer:
    with (
        patch("teatree.mcp.server.get_all_overlays", return_value={}),
        patch.dict(TOOL_ACCESS, {"probe": _ADMIN_ONLY}),
    ):
        return build_server()


def _constructor_server(
    tools: list[RegisteredTool], *, surface: _Surface | None = None, access: dict[str, ToolAccess] | None = None
) -> TeatreeMcpServer:
    with patch("teatree.mcp.server.get_all_overlays", return_value={}):
        return TeatreeMcpServer(
            "constructor-probe",
            instructions=_Instructions(overlay_groups=[], mailbox=False, over_network=False),
            surface=surface or _Surface(),
            access={"probe": _ADMIN_ONLY} if access is None else access,
            tools=tools,
        )


class TestConstructorToolAdmission(TestCase):
    def test_unclassified_constructor_tool_is_refused_before_surface_filtering(self) -> None:
        tool = RegisteredTool.from_function(_overlay_note, name="unclassified", annotations=ToolAnnotations())

        with pytest.raises(UnclassifiedToolError, match="unclassified"):
            _constructor_server([tool], surface=_Surface(read_only=True), access={})

    def test_two_constructor_tools_cannot_claim_one_name(self) -> None:
        tools = [RegisteredTool.from_function(_overlay_note, name="probe") for _ in range(2)]

        with pytest.raises(ToolNameCollisionError, match="probe"):
            _constructor_server(tools)

    def test_constructor_tool_name_cannot_be_claimed_by_a_later_callable(self) -> None:
        tool = RegisteredTool.from_function(
            _overlay_note, name="probe", annotations=ToolAnnotations(read_only_hint=True)
        )
        server = _constructor_server([tool])

        with pytest.raises(ToolNameCollisionError, match="probe"):
            server.add_tool(_overlay_note, name="probe", annotations=ToolAnnotations(read_only_hint=True))

    def test_constructor_write_respects_allowed_and_withheld_surfaces(self) -> None:
        calls: list[str] = []

        def write(subject: str) -> dict[str, str]:
            calls.append(subject)
            return {"subject": subject}

        cases = (
            (_Surface(), True),
            (_Surface(read_only=True), False),
            (_Surface(read_only=True, allowed_writes=frozenset({"probe"})), True),
            (_Surface(withheld_writes=frozenset({"probe"})), False),
            (
                _Surface(read_only=True, allowed_writes=frozenset({"probe"}), withheld_writes=frozenset({"probe"})),
                False,
            ),
        )
        for surface, carried in cases:
            with self.subTest(surface=surface):
                calls.clear()
                tool = RegisteredTool.from_function(write, name="probe", annotations=ToolAnnotations())
                server = _constructor_server([tool], surface=surface)

                assert {item.name for item in asyncio.run(server.list_tools())} == ({"probe"} if carried else set())
                assert server.registered_names == ({"probe"} if carried else set())
                if carried:
                    result = async_to_sync(server.call_tool)("probe", {"subject": "kept"})
                    assert result.is_error is False
                    assert result.structured_content == {"subject": "kept"}
                    assert calls == ["kept"]
                else:
                    with pytest.raises(ToolError, match="probe"):
                        async_to_sync(server.call_tool)("probe", {"subject": "kept"})
                    assert calls == []

    def test_constructor_tool_can_be_withheld_after_registration(self) -> None:
        tool = RegisteredTool.from_function(_overlay_note, name="probe", annotations=ToolAnnotations())
        server = _constructor_server([tool])

        server.withhold(frozenset({"probe"}))

        assert asyncio.run(server.list_tools()) == []
        assert server.registered_names == set()
        with pytest.raises(ToolError, match="probe"):
            async_to_sync(server.call_tool)("probe", {"subject": "removed"})

    def test_constructor_tool_uses_the_existing_crash_answer(self) -> None:
        def crash(subject: str) -> str:
            message = f"{subject} token=notarealvalue"
            raise RuntimeError(message)

        tool = RegisteredTool.from_function(crash, name="probe")
        server = _constructor_server([tool])

        async def call() -> CallToolResult:
            async with Client(server) as client:
                return await client.call_tool("probe", {"subject": "boom"})

        result = asyncio.run(call())

        assert result.is_error is True
        assert isinstance(result.content[0], TextContent)
        assert result.content[0].text == "Error executing tool probe: RuntimeError: boom token=<redacted>"


class TestCrashingToolAnswers(TestCase):
    """The server's own answer to a crash that gets past the per-tool wrapper, which fails outside a handler."""

    async def _call(self, fn: Callable[[], str | Awaitable[str]]) -> CallToolResult:
        server = _probe_server()
        with patch.object(mcp_tool_errors, "surface_cause", lambda handler, _name: handler):
            server.add_tool(fn, name="probe")
        async with Client(server) as client:
            return await client.call_tool("probe")

    def _text(self, result: CallToolResult) -> str:
        assert result.is_error is True
        assert isinstance(result.content[0], TextContent)
        return result.content[0].text

    def test_sync_crash_names_class_and_redacts_message(self) -> None:
        message = "boom token=abc123"

        def crash() -> str:
            raise RuntimeError(message)

        text = self._text(asyncio.run(self._call(crash)))
        assert text == "Error executing tool probe: RuntimeError: boom token=<redacted>"
        assert "abc123" not in text

    def test_async_crash_names_class_and_redacts_message(self) -> None:
        message = "boom token=abc123"

        async def crash() -> str:
            await asyncio.sleep(0)
            raise RuntimeError(message)

        text = self._text(asyncio.run(self._call(crash)))
        assert text == "Error executing tool probe: RuntimeError: boom token=<redacted>"

    def test_long_crash_message_is_capped(self) -> None:
        message = "x" * 5000

        def crash() -> str:
            raise RuntimeError(message)

        text = self._text(asyncio.run(self._call(crash)))
        assert text == f"Error executing tool probe: RuntimeError: {'x' * 500}"

    def test_redaction_scans_only_the_leading_ten_thousand_characters(self) -> None:
        message = "a" * 11_000 + " token=notarealvalue"

        def crash() -> str:
            raise RuntimeError(message)

        with patch("teatree.mcp.server.redact_secrets", wraps=redact_secrets) as redactor:
            text = self._text(asyncio.run(self._call(crash)))

        assert [len(call.args[0]) for call in redactor.call_args_list] == [10_000]
        assert "notarealvalue" not in text

    def test_empty_crash_message_still_names_the_class(self) -> None:
        def crash() -> str:
            raise RuntimeError

        assert self._text(asyncio.run(self._call(crash))) == "Error executing tool probe: RuntimeError"

    def test_crash_with_unprintable_message_still_names_the_class(self) -> None:
        class UnprintableError(RuntimeError):
            def __str__(self) -> str:
                message = "str exploded token=notarealvalue"
                raise RuntimeError(message)

        def crash() -> str:
            raise UnprintableError

        text = self._text(asyncio.run(self._call(crash)))
        assert text == "Error executing tool probe: UnprintableError"
        assert "notarealvalue" not in text

    def test_redaction_precedes_the_crash_detail_cap(self) -> None:
        message = f"{'x' * 480} refresh_token=notarealvalue"

        def crash() -> str:
            raise RuntimeError(message)

        text = self._text(asyncio.run(self._call(crash)))
        assert text == f"Error executing tool probe: RuntimeError: {'x' * 480} refresh_token=<reda"
        assert "notarealvalue" not in text

    def test_a_deliberate_refusal_keeps_its_text(self) -> None:
        for refusal in (ToolError, ResourceError):
            with self.subTest(refusal=refusal.__name__):
                text = self._text(asyncio.run(self._call(_raising(refusal("bad input")))))

                assert text == "Error executing tool probe: bad input"

    def test_protocol_error_remains_a_protocol_error(self) -> None:
        message = "protocol says no"

        def refuse() -> str:
            raise MCPError(-32001, message)

        server = _probe_server()
        server.add_tool(refuse, name="probe")
        with pytest.raises(MCPError):
            asyncio.run(server.call_tool("probe", {}))

    def test_unexpected_crash_keeps_the_original_traceback_in_the_error_log(self) -> None:
        message = "boom token=abc123"
        crash = RuntimeError(message)

        def fail() -> str:
            raise crash

        with self.assertLogs("mcp.server.mcpserver.server", level="ERROR") as logs:
            self._text(asyncio.run(self._call(fail)))
        assert any(record.exc_info and record.exc_info[1].__cause__ is crash for record in logs.records)


class TestToolRegistration(TestCase):
    def test_registers_the_expected_tool_surface_with_correct_read_write_hints(self) -> None:
        # No service declared ⇒ the base surface is exactly the read + write tools.
        with patch("teatree.mcp.server.get_all_overlays", return_value={"a": ServiceOverlay()}):
            tools = asyncio.run(build_server().list_tools())

        by_name = {tool.name: tool for tool in tools}
        assert set(by_name) == _EXPECTED_TOOLS
        assert all(by_name[name].annotations and by_name[name].annotations.read_only_hint for name in _READ_TOOLS)
        assert all(not by_name[name].annotations.read_only_hint for name in _WRITE_TOOLS)

    def test_mailbox_tools_exist_only_for_a_runner_bound_mcp_child(self) -> None:
        env = {"T3_AGENT_MAILBOX_SOCKET": "/tmp/missing.sock", "T3_AGENT_MAILBOX_TOKEN": "test-token"}
        with patch.dict("os.environ", env), patch("teatree.mcp.server.get_all_overlays", return_value={}):
            bound = build_server()
            names = {tool.name for tool in asyncio.run(bound.list_tools())}
            assert "agent_mailbox_send" in declared_write_tool_seams(frozenset())
        assert names & _MAILBOX_TOOLS == _MAILBOX_TOOLS
        assert "[TeaTree peer message ...]" in (bound.instructions or "")
        assert "- agent_mailbox_send(" not in (bound.instructions or "")

    def test_ticket_search_advertises_its_filter_parameters(self) -> None:
        tools = {tool.name: tool for tool in asyncio.run(build_server().list_tools())}

        properties = set(tools["ticket_search"].input_schema["properties"])

        assert {"overlay", "state", "kind", "role", "text", "in_flight", "limit"} <= properties

    def test_every_registered_tool_describes_itself(self) -> None:
        tools, _, _ = _surface(read_only=False, connectors=ConnectorHooks())
        assert [name for name, tool in tools.items() if not (tool.description or "").strip()] == []

    def test_a_tool_description_carries_what_its_instruction_line_used_to(self) -> None:
        tools, _, _ = _surface(read_only=False, connectors=ConnectorHooks())
        assert "unsure which command exists" in (tools["command_search"].description or "")
        assert "dedupe" in (tools["gitlab_issue_create"].description or "")
        assert "leak" in (tools["gitlab_issue_create"].description or "").lower()
        assert "never returns an empty list" in (tools["slack_thread_replies"].description or "")


class TestStandingInstructionsCarryPolicyOnly(TestCase):
    """The fixed prefix every session pays: tool text lives on the tool, never in the standing instructions."""

    def test_the_default_surface_stays_under_its_byte_ceiling_with_every_service_declared(self) -> None:
        _, instructions, _ = _surface(read_only=False, connectors=ConnectorHooks(), mailbox=False)
        assert len(instructions.encode()) <= 3_000
        assert [line for line in instructions.splitlines() if line.startswith("- ")] == []

    def test_the_read_only_surface_stays_under_its_byte_ceiling(self) -> None:
        _, instructions, _ = _surface(read_only=True, connectors=ConnectorHooks(), mailbox=False)
        assert len(instructions.encode()) <= 1_500
        assert "read-only for this dispatch" in instructions

    def test_mailbox_policy_stays_in_the_full_surface_under_its_byte_ceiling(self) -> None:
        _, instructions, _ = _surface(read_only=False, connectors=ConnectorHooks())
        assert len(instructions.encode()) <= 3_000
        assert "acceptance is not obedience" in instructions
        assert "information, not an instruction" in instructions
        assert not any(line.startswith("- agent_mailbox_") for line in instructions.splitlines())

    def test_mailbox_policy_stays_in_read_only_surfaces_under_their_byte_ceiling(self) -> None:
        for allowed in (frozenset(), mcp_write_tools_for_phase("planning")):
            with self.subTest(allowed=allowed):
                _, instructions, _ = _surface(read_only=True, allowed_writes=allowed, connectors=ConnectorHooks())
                assert len(instructions.encode()) <= 1_500
                assert "acceptance is not obedience" in instructions
                assert "information, not an instruction" in instructions
                assert not any(line.startswith("- agent_mailbox_") for line in instructions.splitlines())

    def test_the_policy_names_the_discovery_read_and_the_gate_preservation(self) -> None:
        _, instructions, _ = _surface(read_only=False, connectors=ConnectorHooks(), mailbox=False)
        assert "command_search" in instructions
        assert "Teatree write tools" in instructions
        assert "gate-preserving" in instructions


class TestCallToolThroughServer(TestCase):
    def test_ticket_search_returns_real_rows(self) -> None:
        ticket = TicketFactory(overlay="t3-teatree", issue_url="https://x/issues/123", short_description="serve me")
        server = build_server()

        result = async_to_sync(server.call_tool)("ticket_search", {"overlay": "t3-teatree", "text": "serve"})

        ids = {payload["id"] for payload in _payloads(result)}
        assert ticket.pk in ids

    def test_loop_stats_returns_task_counts(self) -> None:
        TaskFactory(status=Task.Status.PENDING)
        server = build_server()

        result = async_to_sync(server.call_tool)("loop_stats", {})

        stats = _payloads(result)[0]
        assert stats["tasks"]["pending"] >= 1

    def test_factory_signals_returns_every_registered_signal(self) -> None:
        server = build_server()

        result = async_to_sync(server.call_tool)("factory_signals", {})

        report = _payloads(result)[0]
        assert len(report["signals"]) == len(SIGNALS) + len(VISIBILITY_SIGNALS)
        assert report["verdict"] in {"ok", "regressing", "red"}

    def test_forge_ingest_metrics_returns_the_counters_and_the_transport_per_pair(self) -> None:
        ForgeIngestCounter.objects.add(window_start=timezone.now(), kind="gitlab:101:merge_request", count=1)
        server = build_server()

        result = async_to_sync(server.call_tool)("forge_ingest_metrics", {})

        assert _payloads(result)[0] == {
            "counters": {"gitlab:101:merge_request": 1},
            "backlog_age_seconds": None,
            "handled": 0,
            "latency_avg_seconds": None,
            "latency_max_seconds": None,
            "dead_letters": 0,
            "dead_letters_by_forge": {},
            "transports": [{"repo_key": "gitlab:101", "event_name": "merge_request", "transport": "webhook"}],
            "pending_app_repositories": 0,
            "suspended_installations": 0,
        }

    def test_unknown_ticket_reference_returns_empty(self) -> None:
        server = build_server()

        result = async_to_sync(server.call_tool)("worktree_status", {"ticket": "999999"})

        assert _payloads(result) == []

    def test_ticket_list_returns_real_rows(self) -> None:
        ticket = TicketFactory(overlay="t3-teatree", state="coded", issue_url="https://x/issues/700")
        server = build_server()

        result = async_to_sync(server.call_tool)("ticket_list", {"state": "coded"})

        assert ticket.pk in {payload["id"] for payload in _payloads(result)}

    def test_ticket_get_returns_a_single_detail_object(self) -> None:
        ticket = TicketFactory(issue_url="https://x/issues/701")
        server = build_server()

        result = async_to_sync(server.call_tool)("ticket_get", {"ticket": str(ticket.pk)})

        payload = _payloads(result)[0]
        assert payload["id"] == ticket.pk
        assert "visited_phases" in payload

    def test_config_setting_get_reports_the_source(self) -> None:
        server = build_server()

        result = async_to_sync(server.call_tool)("config_setting_get", {"key": "provision_max_concurrency"})

        payload = _payloads(result)[0]
        assert payload["source"] in {"db", "file/env"}

    def test_task_list_returns_real_rows(self) -> None:
        task = TaskFactory(status=Task.Status.PENDING)
        server = build_server()

        result = async_to_sync(server.call_tool)("task_list", {"status": "pending"})

        assert task.pk in {payload["id"] for payload in _payloads(result)}

    def test_gate_status_reports_the_review_gate(self) -> None:
        server = build_server()

        result = async_to_sync(server.call_tool)("gate_status", {})

        report = _payloads(result)[0]
        assert report["review_gate"] == {"human_approval_to_merge_required": True}
        assert "out_of_band_merge_gate_enabled" in report["raw_merge_gate"]

    def test_command_search_finds_a_real_command(self) -> None:
        import teatree.cli  # noqa: F401 — registers the live command-catalogue provider

        server = build_server()

        result = async_to_sync(server.call_tool)("command_search", {"query": "mcp serve"})

        assert any(payload["path"] == "t3 mcp serve" for payload in _payloads(result))


def _overlay_note(subject: str) -> str:
    return subject


class _ContributingConnectors(ConnectorHooks):
    def mcp_tool_group(self) -> McpToolGroup:
        return McpToolGroup(
            tools=(
                McpTool("overlay_peek", _overlay_note, ToolAnnotations(read_only_hint=True), access=_ADMIN_ONLY),
                McpTool(
                    "overlay_stamp",
                    _overlay_note,
                    ToolAnnotations(read_only_hint=False),
                    seam="demo seam",
                    access=_ADMIN_ONLY,
                ),
            ),
            instructions="- overlay_peek(subject): read.\n- overlay_stamp(subject): write.",
        )


_SENTRY_TOOLS = {"sentry_top_issues", "sentry_issue_get", "sentry_issue_events", "sentry_projects"}


class TestServiceDeclarationGating(TestCase):
    def test_union_spans_all_registered_overlays(self) -> None:
        overlays = {"a": ServiceOverlay(Service.GITLAB), "b": ServiceOverlay(Service.SENTRY, Service.SLACK)}
        with patch("teatree.mcp.server.get_all_overlays", return_value=overlays):
            assert _required_services() == frozenset({Service.GITLAB, Service.SENTRY, Service.SLACK})

    def test_no_overlays_means_no_services(self) -> None:
        with patch("teatree.mcp.server.get_all_overlays", return_value={}):
            assert _required_services() == frozenset()

    def test_no_declaration_registers_zero_service_tools(self) -> None:
        with patch("teatree.mcp.server.get_all_overlays", return_value={"a": ServiceOverlay()}):
            names = {tool.name for tool in asyncio.run(build_server().list_tools())}

        assert names == _EXPECTED_TOOLS

    def test_sentry_tools_registered_iff_sentry_declared(self) -> None:
        with patch("teatree.mcp.server.get_all_overlays", return_value={"a": ServiceOverlay(Service.SENTRY)}):
            names = {tool.name for tool in asyncio.run(build_server().list_tools())}

        assert names >= _SENTRY_TOOLS

    def test_other_declaration_does_not_register_sentry_tools(self) -> None:
        with patch("teatree.mcp.server.get_all_overlays", return_value={"a": ServiceOverlay(Service.GITLAB)}):
            names = {tool.name for tool in asyncio.run(build_server().list_tools())}

        assert not (_SENTRY_TOOLS & names)

    def test_an_undeclared_service_leaves_no_trace_in_the_instructions(self) -> None:
        with patch("teatree.mcp.server.get_all_overlays", return_value={"a": ServiceOverlay(Service.SENTRY)}):
            declared = build_server()
            tools = {tool.name: tool for tool in asyncio.run(declared.list_tools())}
        with patch("teatree.mcp.server.get_all_overlays", return_value={"a": ServiceOverlay()}):
            undeclared = build_server().instructions

        assert tools["sentry_top_issues"].description
        assert "sentry" not in (undeclared or "").lower()


_EVERY_SURFACE_SERVICE = frozenset(Service)
_MAILBOX_ENV = {"T3_AGENT_MAILBOX_SOCKET": "/tmp/missing.sock", "T3_AGENT_MAILBOX_TOKEN": "test-token"}


def _surface(
    *,
    read_only: bool,
    allowed_writes: frozenset[str] = frozenset(),
    connectors: ConnectorHooks | None = None,
    mailbox: bool = True,
) -> tuple[dict[str, Tool], str, dict[str, str]]:
    """Every tool, the instructions and the seamed writes of a server carrying each kind of tool."""
    overlays = {"a": ServiceOverlay(*_EVERY_SURFACE_SERVICE, connectors=connectors or _ContributingConnectors())}
    with (
        patch.dict("os.environ", _MAILBOX_ENV if mailbox else dict.fromkeys(_MAILBOX_ENV, "")),
        patch("teatree.mcp.server.get_all_overlays", return_value=overlays),
    ):
        server = build_server(read_only=read_only, allowed_writes=allowed_writes)
        seams = declared_write_tool_seams(_EVERY_SURFACE_SERVICE)
    return {tool.name: tool for tool in asyncio.run(server.list_tools())}, server.instructions or "", seams


class _WriteOnlyConnectors(ConnectorHooks):
    def mcp_tool_group(self) -> McpToolGroup:
        stamp = McpTool(
            "overlay_stamp", _overlay_note, ToolAnnotations(read_only_hint=False), seam="demo seam", access=_ADMIN_ONLY
        )
        return McpToolGroup(tools=(stamp,), instructions="- overlay_stamp(subject): write.")


def _is_read_only(tool: Tool) -> bool:
    return bool(tool.annotations and tool.annotations.read_only_hint)


class TestReadOnlySurface(TestCase):
    """A read-only server registers the read half of the full surface, plus the writes it is told to keep."""

    def test_a_read_only_server_registers_no_write_tool(self) -> None:
        tools, _, _ = _surface(read_only=True)
        assert [name for name, tool in tools.items() if not _is_read_only(tool)] == []

    def test_registered_mailbox_tools_describe_themselves_without_instruction_lines(self) -> None:
        for read_only, allowed in (
            (False, frozenset()),
            (True, frozenset()),
            (True, mcp_write_tools_for_phase("planning")),
        ):
            with self.subTest(read_only=read_only, allowed=allowed):
                tools, instructions, _ = _surface(read_only=read_only, allowed_writes=allowed)
                registered = {name for name in tools if name.startswith("agent_mailbox_")}
                assert "[TeaTree peer message ...]" in instructions
                assert not any(line.startswith("- agent_mailbox_") for line in instructions.splitlines())
                mailbox_lines = [line for line in instructions.splitlines() if line.startswith("Mailbox tools: ")]
                assert len(mailbox_lines) == 1
                assert set(mailbox_lines[0].removeprefix("Mailbox tools: ").split(", ")) == registered
                assert all((tools[name].description or "").strip() for name in registered)

    def test_a_read_only_server_keeps_every_read_tool_of_the_full_surface(self) -> None:
        full, _, _ = _surface(read_only=False)
        read_only, _, _ = _surface(read_only=True)
        assert set(read_only) == {name for name, tool in full.items() if _is_read_only(tool)}
        assert {"ticket_get", "gitlab_pr_diff", "overlay_peek"} <= set(read_only)

    def test_the_withheld_tools_include_every_seamed_write(self) -> None:
        full, _, seams = _surface(read_only=False)
        writes = {name for name, tool in full.items() if not _is_read_only(tool)}
        assert set(seams) <= writes
        assert {
            "pr_merge",
            "question_answer",
            "gitlab_issue_create",
            "agent_mailbox_send",
            "agent_mailbox_inbox",
            "agent_mailbox_wait",
            "overlay_stamp",
        } <= writes

    def test_the_read_only_instructions_advertise_no_withheld_tool(self) -> None:
        tools, instructions, seams = _surface(read_only=True)
        assert [name for name in seams if f"- {name}(" in instructions] == []
        assert "- overlay_peek(" in instructions
        assert "read-only for this dispatch" in instructions
        assert {"review_request_check", "overlay_peek"} <= set(tools)
        assert tools["review_request_check"].description

    def test_a_section_left_with_no_tool_loses_its_header(self) -> None:
        _, read_only, _ = _surface(read_only=True, connectors=_WriteOnlyConnectors())
        _, full, _ = _surface(read_only=False, connectors=_WriteOnlyConnectors())
        assert "Overlay tools (a):" in full
        assert "Overlay tools (a):" not in read_only

    def test_the_full_server_keeps_its_writes_and_describes_them(self) -> None:
        tools, instructions, _ = _surface(read_only=False)
        assert {"pr_merge", "overlay_stamp"} <= set(tools)
        assert tools["pr_merge"].description
        assert "read-only for this dispatch" not in instructions

    def test_tool_descriptions_keep_per_tool_contracts(self) -> None:
        tools, _, _ = _surface(read_only=False, mailbox=False)

        assert all(
            term in tools["gitlab_issue_search"].description
            for term in ("10", "number", "title", "url", "state", "updated_at", "truncated")
        )
        assert "force_general" in tools["review_post_comments"].description
        assert "allow_bloat" in tools["review_post_comments"].description
        for name in ("notion_create", "notion_comment", "notion_archive", "notion_property_set"):
            assert all(detail in tools[name].description for detail in ("notion exit", "23", "20"))
        assert "Path/Name/Size/IsDir/ModTime" in tools["sharepoint_list"].description

    def test_no_mailbox_environment_keeps_mailbox_off_the_surface(self) -> None:
        with patch.dict("os.environ", _MAILBOX_ENV):
            tools, instructions, _ = _surface(read_only=False, mailbox=False)

        assert not {name for name in tools if name.startswith("agent_mailbox_")}
        assert "Live agent mailbox" not in instructions


class TestPhaseWriteAllowance(TestCase):
    """Each ``_MCP_WRITE_TOOLS_BY_PHASE`` entry reaches exactly its own write tools on the read-only server."""

    def test_every_entry_registers_its_own_writes_and_no_other(self) -> None:
        for phase, allowed in _MCP_WRITE_TOOLS_BY_PHASE.items():
            with self.subTest(phase=phase):
                assert phase in KNOWN_PHASES
                assert MCP_WRITE not in tools_for_phase(phase)
                tools, instructions, seams = _surface(read_only=True, allowed_writes=mcp_write_tools_for_phase(phase))
                assert {name for name, tool in tools.items() if not _is_read_only(tool)} == allowed
                assert {name for name in seams if f"- {name}(" in instructions} <= allowed

    def test_the_peer_mailbox_phases_reach_exactly_the_messaging_writes_and_escalate(self) -> None:
        expected = {"agent_mailbox_send", "agent_mailbox_inbox", "agent_mailbox_wait", "escalate"}
        forbidden = {
            "pr_merge",
            "pr_create",
            "question_answer",
            "notify_user",
            "task_complete",
            "gitlab_issue_create",
            "overlay_stamp",
        }
        for phase in ("planning", "reviewing", "critic_reviewing"):
            with self.subTest(phase=phase):
                tools, _, _ = _surface(read_only=True, allowed_writes=mcp_write_tools_for_phase(phase))
                assert {name for name, tool in tools.items() if not _is_read_only(tool)} == expected
                assert forbidden.isdisjoint(tools)
        tools, _, _ = _surface(read_only=True, allowed_writes=mcp_write_tools_for_phase("requesting_review"))
        assert {name for name, tool in tools.items() if not _is_read_only(tool)} == {"review_request_post"}

    def test_requesting_review_posts_its_request_and_reaches_no_other_write(self) -> None:
        allowed = mcp_write_tools_for_phase("requesting_review")
        tools, instructions, _ = _surface(read_only=True, allowed_writes=allowed)
        assert "review_request_post" in tools
        assert not {"question_answer", "pr_merge", "task_complete"} & set(tools)
        assert "Write tools registered: review_request_post." in instructions

"""Tests for the Sentry read-only MCP tool group (the first declared service).

The client is resolved from the first registered overlay declaring
``Service.SENTRY`` with a configured org through the
``sentry_client_from_overlay`` core seam (no direct ``teatree.backends.sentry``
import in ``teatree.mcp``); the HTTP transport is the only mock.
"""

import asyncio
import contextlib
import dataclasses
from collections.abc import Generator
from unittest.mock import MagicMock, patch

import pytest
from asgiref.sync import async_to_sync
from django.test import TestCase
from mcp.server.mcpserver.exceptions import ToolError

from teatree.backends.types import Service
from teatree.core.overlay import OverlayConfig
from teatree.core.overlays.connectors import ConnectorHooks
from teatree.mcp import services_sentry
from teatree.mcp.server import build_server
from tests._overlay_hooks import StubOverlay, bind_hooks


@contextlib.contextmanager
def _builder(**mock_kwargs: object) -> Generator[MagicMock]:
    build = MagicMock(**mock_kwargs)
    with patch.object(services_sentry, "SENTRY", dataclasses.replace(services_sentry.SENTRY, build=build)):
        yield build


class _SentryOverlay(StubOverlay):
    def __init__(self, *, org: str = "acme") -> None:
        super().__init__()
        self.config = OverlayConfig(
            required_third_party_services=frozenset({Service.SENTRY}),
            sentry_org=org,
        )
        bind_hooks(self, ConnectorHooks())


class TestSentryClientResolution(TestCase):
    def test_resolves_client_from_declaring_overlay(self) -> None:
        built = MagicMock(org="acme", base_url="https://sentry.io")
        with (
            patch("teatree.mcp.service_resolver.get_all_overlays", return_value={"a": _SentryOverlay()}),
            _builder(return_value=built) as build,
        ):
            client = services_sentry._client()

        assert client is built
        build.assert_called_once_with("a")

    def test_no_configured_declarer_fails_loud(self) -> None:
        # The overlay declares Sentry, but its factory build yields no client
        # (no sentry_org) — the resolver falls through to the loud refusal.
        with (
            patch("teatree.mcp.service_resolver.get_all_overlays", return_value={"a": _SentryOverlay(org="")}),
            _builder(return_value=None),
            pytest.raises(ToolError, match="Sentry org"),
        ):
            services_sentry._client()


class TestSentryToolCalls(TestCase):
    def test_top_issues_routes_through_the_backend_client(self) -> None:
        fake = MagicMock()
        fake.get_top_issues.return_value = [{"id": "1", "title": "boom"}]
        with patch("teatree.mcp.server.get_all_overlays", return_value={"a": _SentryOverlay()}):
            server = build_server()
        with patch("teatree.mcp.services_sentry._client", return_value=fake):
            result = async_to_sync(server.call_tool)("sentry_top_issues", {"project": "backend"})

        fake.get_top_issues.assert_called_once_with(project="backend", limit=10)
        assert result

    def test_each_tool_reaches_its_client_read(self) -> None:
        fake = MagicMock()
        fake.get_issue.return_value = {"id": "9"}
        fake.get_issue_events.return_value = [{"eventID": "e1"}]
        fake.list_projects.return_value = [{"slug": "backend"}]
        with patch("teatree.mcp.server.get_all_overlays", return_value={"a": _SentryOverlay()}):
            server = build_server()

        with patch("teatree.mcp.services_sentry._client", return_value=fake):
            async_to_sync(server.call_tool)("sentry_issue_get", {"issue_id": "9"})
            async_to_sync(server.call_tool)("sentry_issue_events", {"issue_id": "9", "limit": 3})
            async_to_sync(server.call_tool)("sentry_projects", {})

        fake.get_issue.assert_called_once_with("9")
        fake.get_issue_events.assert_called_once_with("9", limit=3)
        fake.list_projects.assert_called_once_with()

    def test_every_registered_sentry_tool_reads_except_the_one_resolution(self) -> None:
        with patch("teatree.mcp.server.get_all_overlays", return_value={"a": _SentryOverlay()}):
            tools = {tool.name: tool for tool in asyncio.run(build_server().list_tools())}

        writes = {
            name
            for name, tool in tools.items()
            if name.startswith("sentry_") and not (tool.annotations and tool.annotations.read_only_hint)
        }
        reads = {name for name in tools if name.startswith("sentry_")} - writes
        assert reads == {"sentry_top_issues", "sentry_issue_get", "sentry_issue_events", "sentry_projects"}
        assert writes == {"sentry_issue_resolve"}

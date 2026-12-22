"""Opt-in real read-only phase exchange and MCP grant proof."""

import asyncio
import os
from unittest.mock import patch

import pytest
from django.test import TestCase
from mcp.types import Tool

from teatree.agents.coordinator_capabilities import serve_flags_for_task
from teatree.agents.live_mailbox import shared_broker
from teatree.core.mcp_registration import READ_ONLY_ARG, allowed_writes_of
from teatree.core.modelkit.phase_tools import mcp_write_tools_for_phase
from teatree.core.models import Session, Task
from teatree.mcp.server import build_server
from tests.factories import planned_ticket
from tests.integration.live_control.live_proof import run_pair


@pytest.mark.integration
@pytest.mark.timeout(360)
class LivePhaseTests(TestCase):
    def setUp(self) -> None:
        super().setUp()
        if os.environ.get("T3_LIVE_PHASES") != "1":
            self.skipTest("set T3_LIVE_PHASES=1 for authenticated phase proof")

    def _tools(self, *, read_only: bool, allowed_writes: frozenset[str]) -> list[Tool]:
        broker = shared_broker()
        identity = broker.register(room="live-phase-catalog", harness="claude_sdk", label="catalog")
        try:
            with (
                patch.dict(os.environ, identity.mcp_env()),
                patch("teatree.mcp.server.get_all_overlays", return_value={}),
            ):
                server = build_server(read_only=read_only, allowed_writes=allowed_writes)
                return asyncio.run(server.list_tools())
        finally:
            broker.unregister(identity.address)

    def _prove_phase(self, phase: str) -> None:
        tools = self._tools(read_only=True, allowed_writes=mcp_write_tools_for_phase(phase))
        writable = {tool.name for tool in tools if not tool.annotations or not tool.annotations.read_only_hint}
        assert writable == {"agent_mailbox_send", "agent_mailbox_inbox", "agent_mailbox_wait", "escalate"}
        run_pair("claude_sdk", "claude_sdk", phase=phase, sender_phase=phase, round_trip=True)

    def test_planning_sends_and_receives_with_mailbox_only_writes(self) -> None:
        self._prove_phase("planning")

    def test_reviewing_sends_and_receives_with_mailbox_only_writes(self) -> None:
        self._prove_phase("reviewing")

    def test_critic_reviewing_sends_and_receives_with_mailbox_only_writes(self) -> None:
        self._prove_phase("critic_reviewing")

    def test_an_admins_coordinating_run_sends_and_receives_with_every_mailbox_tool(self) -> None:
        ticket = planned_ticket()
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="coordinating")
        task.merge_slack_origin(asker_level="admin")
        flags = serve_flags_for_task(task)

        tools = self._tools(read_only=READ_ONLY_ARG in flags, allowed_writes=allowed_writes_of(flags) or frozenset())

        assert {tool.name for tool in tools} >= {
            "agent_mailbox_self",
            "agent_mailbox_peers",
            "agent_mailbox_send",
            "agent_mailbox_inbox",
            "agent_mailbox_wait",
        }
        run_pair(
            "claude_sdk",
            "claude_sdk",
            phase="coordinating",
            sender_phase="planning",
            round_trip=True,
        )

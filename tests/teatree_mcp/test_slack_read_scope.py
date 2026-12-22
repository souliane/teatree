"""The bot's Slack reads reach the channels the bot is in and the caller's own direct message with it, nothing else."""

import ast
from pathlib import Path
from typing import cast
from unittest.mock import patch

import httpx
import pytest
from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from django.test import TestCase
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from teatree.backends.slack import http as slack_http
from teatree.backends.slack.bot import SlackBotBackend
from teatree.core.models import OperatorIdentity
from teatree.mcp import services_slack
from teatree.mcp.access import Caller, CallerKind, acting_as, run_caller
from teatree.types import AskerLevel, RawAPIDict
from tests.factories import TaskFactory, TicketFactory

DM_A, DM_B, MPIM, BOT_CHANNEL, PRIVATE_ELSEWHERE = "D0ALICE", "D0BOB", "G0GROUP", "C0TEAM", "C0SECRET"
THREAD = "1700000000.000100"
_INFO: dict[str, RawAPIDict] = {
    DM_A: {"ok": True, "channel": {"id": DM_A, "is_im": True, "user": "U0ALICE"}},
    DM_B: {"ok": True, "channel": {"id": DM_B, "is_im": True, "user": "U0BOB"}},
    MPIM: {"ok": True, "channel": {"id": MPIM, "is_mpim": True, "is_private": True}},
    BOT_CHANNEL: {"ok": True, "channel": {"id": BOT_CHANNEL, "is_private": True, "is_member": True}},
    PRIVATE_ELSEWHERE: {"ok": False, "error": "channel_not_found"},
}
_MESSAGES: list[RawAPIDict] = [{"ts": THREAD, "text": "the conversation"}]


def _person(name: str, slack_id: str) -> Caller:
    user = get_user_model().objects.create(username=name)
    OperatorIdentity.objects.create(user=user, platform="gitlab", handle=name)
    OperatorIdentity.objects.create(user=user, platform="slack", handle=slack_id)
    return Caller(f"gitlab:{name}", AskerLevel.ADMIN, CallerKind.PERSON, "https")


def _serve_slack(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    asked: list[str] = []

    def fake_get(url: str, **kwargs: object) -> httpx.Response:
        method = url.rsplit("/", 1)[1]
        channel = str(cast("dict[str, object]", kwargs["params"]).get("channel", ""))
        asked.append(f"{method} {channel}")
        body: RawAPIDict = {"ok": True, "messages": _MESSAGES, "permalink": f"https://slack/{channel}"}
        if method == "conversations.info":
            body = _INFO[channel]
        return httpx.Response(200, json=body, request=httpx.Request("GET", url))

    def fake_post(url: str, **kwargs: object) -> httpx.Response:
        _ = kwargs
        return httpx.Response(200, json={"ok": True, "user_id": "UBOT"}, request=httpx.Request("POST", url))

    monkeypatch.setattr(slack_http.httpx, "get", fake_get)
    monkeypatch.setattr(slack_http.httpx, "post", fake_post)
    return asked


def _server() -> MCPServer:
    server = MCPServer(name="slack-read-scope")
    services_slack.register(server)
    return server


_READS: dict[str, dict[str, str]] = {
    "slack_channel_history": {},
    "slack_thread_replies": {"thread_ts": THREAD},
    "slack_permalink": {"ts": THREAD},
}


class SlackReadScopeTests(TestCase):
    @pytest.fixture(autouse=True)
    def _slack(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.asked = _serve_slack(monkeypatch)

    def setUp(self) -> None:
        self.alice = _person("alice", "U0ALICE")
        self.bob = _person("bob", "U0BOB")

    def _read(self, caller: Caller, tool: str, channel: str) -> object:
        backend = SlackBotBackend(bot_token="xoxb-bot", user_token="xoxp-user")
        with acting_as(caller), patch.object(services_slack, "_client", return_value=backend):
            return async_to_sync(_server().call_tool)(tool, {"channel": channel, **_READS[tool]})

    def _refused(self, caller: Caller, tool: str, channel: str) -> str:
        with pytest.raises(ToolError) as refused:
            self._read(caller, tool, channel)
        return str(refused.value)

    def _read_slack(self) -> list[str]:
        return [call for call in self.asked if not call.startswith("conversations.info")]

    def test_an_admin_cannot_read_the_bots_direct_message_with_another_admin(self) -> None:
        refusals = [self._refused(self.bob, tool, DM_A) for tool in _READS]

        assert all("direct message between the bot and someone else" in why for why in refusals)
        assert self._read_slack() == []

    def test_an_admin_reads_his_own_direct_message_with_the_bot(self) -> None:
        for tool in _READS:
            assert self._read(self.bob, tool, DM_B)

        assert len(self._read_slack()) == len(_READS)

    def test_a_channel_the_bot_is_in_is_readable(self) -> None:
        assert self._read(self.bob, "slack_channel_history", BOT_CHANNEL)

    def test_a_private_channel_the_bot_is_not_in_is_refused(self) -> None:
        assert "Slack did not say what it is" in self._refused(self.bob, "slack_channel_history", PRIVATE_ELSEWHERE)
        assert self._read_slack() == []

    def test_a_group_direct_message_is_refused(self) -> None:
        assert "group direct message" in self._refused(self.alice, "slack_thread_replies", MPIM)
        assert self._read_slack() == []

    def test_a_run_reads_its_requesters_direct_message_and_never_another_persons(self) -> None:
        run = run_caller(TaskFactory(ticket=TicketFactory(requested_by="slack:U0BOB")).pk, colleague=False)

        assert self._read(run, "slack_thread_replies", DM_B)
        assert "someone else" in self._refused(run, "slack_thread_replies", DM_A)

    def test_a_run_nobody_asked_for_reads_no_direct_message(self) -> None:
        run = run_caller(TaskFactory(ticket=TicketFactory(requested_by="")).pk, colleague=False)

        assert "someone else" in self._refused(run, "slack_channel_history", DM_A)
        assert self._read(run, "slack_channel_history", BOT_CHANNEL)


def test_every_bot_token_read_tool_passes_the_one_decision() -> None:
    source = Path(services_slack.__file__).read_text(encoding="utf-8")
    reads = {"fetch_channel_history_or_refuse", "fetch_thread_replies", "get_permalink", "fetch_mentions"}
    gates = [
        node.value.func.id
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Attribute)
        and node.attr in reads
        and isinstance(node.value, ast.Call)
        and isinstance(node.value.func, ast.Name)
    ]
    assert gates == ["_readable"] * 3
    assert "client.fetch_mentions(since=since) if not read_refusal(" in source
    assert source.count("read_refusal(") == 2

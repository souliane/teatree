"""An admin's Slack message becomes exactly one filed ask on a deployed box: the loop stored off, no dial value."""

import asyncio
import datetime as dt
import json
import re
from collections.abc import Iterator
from contextlib import contextmanager
from io import StringIO
from unittest.mock import patch

import httpx
import pytest
from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase
from django.utils import timezone

from teatree.agent_sandbox.grants import GrantScope
from teatree.agents.dispatch_refusal import pre_harness_refusal
from teatree.backends.slack.bot import SlackBotBackend
from teatree.backends.slack.http import SlackHttpClient
from teatree.backends.types import Service
from teatree.boot.boot_converge import stored_registry, switched_on_registry
from teatree.box_probe.box_probe_rows import State
from teatree.box_probe.owner_message_filing_probe import owner_message_filing_verdict
from teatree.core.mcp_registration import serve_flags_for_phase
from teatree.core.models import ConfigSetting, OperatorIdentity, Task
from teatree.core.models.approval_dial import DIAL_CONFIG_KEY
from teatree.core.models.approval_policy import OWNER_MESSAGE_FILING
from teatree.core.models.pending_chat_injection import DmContext, PendingChatInjection
from teatree.core.models.ticket_start_record import refuse_unapproved_start
from teatree.mcp.access import TOOL_ACCESS, Caller, CallerKind, acting_as, listed_to, run_caller
from teatree.mcp.run_scope import ticket_references
from teatree.mcp.server import build_server
from teatree.mcp.services_slack import _slack_thread_replies
from teatree.ops.models.owner_ask import OwnerAsk
from teatree.ops.models.owner_ask_dispatch import FILING_PHASE, filing_workers_of
from teatree.ops.models.owner_ask_message import Disposition, OwnerAskMessage
from teatree.owner_asks.owner_ask_settings import LOOP_ENABLED, loop_enabled
from teatree.owner_asks.scanner import OwnerAskLoopScanner
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.types import AskerLevel, RawAPIDict
from teatree.utils.forge_http import ForgeConnections
from tests._agent_sandbox_bridge_kit import running_bridge
from tests._factory_owned import SRC_ROOT
from tests._owner_ask_kit import OWNER_SLACK_ID, register_owner, switch_loop

ADMIN_CHANNEL = "C0ADMIN1234"
THREAD = "1796100000.000100"
MESSAGE_TS = "1796100060.000200"
WORDS = "make the weekly status page list the open merge requests first"
SUMMARY = "Status page: open merge requests listed first"
BOT_TOKEN = "xoxb-bot"
_SLACK_READ = re.compile(r'slack_thread_replies tool, channel="(?P<channel>[^"]+)" thread_ts="(?P<ts>[^"]+)"')


@contextmanager
def stubbed_forge() -> Iterator[list[str]]:
    calls: list[str] = []

    def answer(_self: ForgeConnections, method: str, url: str, _attempt: object) -> httpx.Response:
        calls.append(f"{method} {url}")
        return httpx.Response(200, json={}, request=httpx.Request(method, url))

    with patch.object(ForgeConnections, "send", answer):
        yield calls


def _admin_writes_in_slack() -> OwnerAskMessage:
    row = PendingChatInjection.record(
        channel=ADMIN_CHANNEL,
        slack_ts=MESSAGE_TS,
        text=WORDS,
        overlay=FACTORY_OVERLAY,
        context=DmContext(user_id=OWNER_SLACK_ID, thread_ts=THREAD),
    )
    assert row is not None
    return OwnerAskMessage.objects.get(pending_chat_injection=row)


def _worker_reads_what_its_brief_points_at(worker: Task) -> str:
    pointer = _SLACK_READ.search(worker.execution_reason)
    assert pointer is not None, worker.execution_reason
    if not OperatorIdentity.objects.filter(platform="slack", handle=OWNER_SLACK_ID).exists():
        owner = get_user_model().objects.create(username="owner-slack")
        OperatorIdentity.objects.create(user=owner, platform="slack", handle=OWNER_SLACK_ID)
    asked: list[tuple[str, str, object, object]] = []

    def slack_answers(_self: SlackHttpClient, method: str, *, token: str, params: dict[str, str | int]) -> RawAPIDict:
        asked.append((method, token, params.get("channel"), params.get("ts")))
        if method == "conversations.info":
            return {"ok": True, "channel": {"id": params["channel"], "is_im": True, "user": OWNER_SLACK_ID}}
        thread = [{"ts": THREAD, "text": "earlier"}, {"ts": MESSAGE_TS, "user": OWNER_SLACK_ID, "text": WORDS}]
        return {"ok": True, "messages": thread}

    with (
        patch.object(SlackHttpClient, "get", slack_answers),
        patch("teatree.mcp.services_slack._client", return_value=SlackBotBackend(bot_token=BOT_TOKEN)),
        acting_as(run_caller(worker.pk, colleague=False)),
    ):
        replies = async_to_sync(_slack_thread_replies)(pointer["channel"], pointer["ts"])
    assert asked == [
        ("conversations.info", BOT_TOKEN, ADMIN_CHANNEL, None),
        ("conversations.replies", BOT_TOKEN, ADMIN_CHANNEL, MESSAGE_TS),
    ]
    return next(str(reply["text"]) for reply in replies if reply["ts"] == pointer["ts"])


def _followup_pass() -> dict[str, list[int]]:
    signals = OwnerAskLoopScanner().scan()
    return {name: ids for signal in signals for name, ids in signal.payload.items() if name != "unreadable"}


def _bridged_file_argv(worker: Task, *args: str) -> list[str]:
    with running_bridge() as bridge:
        token = bridge.grants.mint(
            task_id=worker.pk,
            mcp_flags=(),
            lifetime_seconds=60,
            scope=GrantScope(ticket_references(worker.ticket), worker.phase),
        )
        result = bridge.client(token, "t3", "teatree", "asks", "file", *args)
    assert result.returncode == 0, result.stderr
    argv = json.loads(result.stdout)["argv"]
    assert argv[:2] == ["teatree", "asks"]
    return argv[2:]


def _modules_matching(pattern: str) -> set[str]:
    return {
        path.relative_to(SRC_ROOT).as_posix()
        for path in SRC_ROOT.rglob("*.py")
        if "migrations" not in path.parts and re.search(pattern, path.read_text(encoding="utf-8"))
    }


def test_whether_filing_may_run_is_decided_in_one_place() -> None:
    assert _modules_matching(r"FILING_STARTS_MIGRATION\b") == {"owner_asks/filing.py"}
    assert _modules_matching(r"owner_said_yes_to\(OWNER_MESSAGE_FILING\)") == {
        "owner_asks/filing.py",
        "ops/models/owner_ask_dispatch.py",
    }
    assert "box_probe/owner_message_filing_probe.py" not in _modules_matching(r"owner_said_yes_to\(")
    assert _modules_matching(r"SWITCHED_ON_AT_DEPLOY\b") == {"owner_asks/owner_ask_settings.py"}


def _the_deploy_runs() -> None:
    merged = switched_on_registry(stored_registry(), FACTORY_OVERLAY)
    assert merged is not None
    ConfigSetting.objects.set_value("overlays", merged)


@pytest.mark.real_start_gate
class TestAnAdminMessageIsFiledOnceOnABoxLikeCentral(TestCase):
    def setUp(self) -> None:
        register_owner()
        switch_loop(on=False)
        assert OWNER_MESSAGE_FILING not in (ConfigSetting.objects.get_effective(DIAL_CONFIG_KEY) or {})

    def test_the_deploy_turns_the_loop_on_and_the_message_is_filed_once_and_its_ask_gets_a_worker(self) -> None:
        _the_deploy_runs()
        assert loop_enabled()
        message = _admin_writes_in_slack()
        assert owner_message_filing_verdict()[0] is State.WARN

        with stubbed_forge() as forge_calls:
            assert _followup_pass()["filing"] == [message.pk]
            worker = filing_workers_of(message.pk).get()
            assert Task.objects.claimable(FACTORY_OVERLAY).filter(pk=worker.pk).exists()
            refuse_unapproved_start(worker.ticket, phase=worker.phase)
            assert pre_harness_refusal(worker, phase=worker.phase) is None
            assert WORDS not in worker.execution_reason
            assert _worker_reads_what_its_brief_points_at(worker) == WORDS

            argv = _bridged_file_argv(worker, str(message.pk), "--summary", SUMMARY)
            call_command("asks", *argv, stdout=StringIO())

            after = _followup_pass()

        assert forge_calls == []
        message.refresh_from_db()
        assert message.disposition == Disposition.FILED
        ask = OwnerAsk.objects.get()
        assert ask.pk == message.ask_id
        assert after.get("filing", []) == []
        assert after["dispatched"] == [ask.pk]
        assert filing_workers_of(message.pk).count() == 1
        with pytest.raises(CommandError, match="already has a disposition"):
            call_command("asks", *argv, stdout=StringIO())
        assert OwnerAsk.objects.count() == 1
        state, detail = owner_message_filing_verdict()
        assert state is State.OK, detail

    def test_before_the_deploy_the_message_is_still_filed_but_the_check_is_red_for_the_loop(self) -> None:
        message = _admin_writes_in_slack()

        assert _followup_pass()["filing"] == [message.pk]

        state, detail = owner_message_filing_verdict()
        assert state is State.RED
        assert LOOP_ENABLED in detail

    def test_a_worker_that_never_files_turns_the_deploy_check_red_after_the_stall_window(self) -> None:
        _the_deploy_runs()
        message = _admin_writes_in_slack()
        assert _followup_pass()["filing"] == [message.pk]

        state, detail = owner_message_filing_verdict(now=timezone.now() + dt.timedelta(hours=2))

        assert state is State.RED
        assert f"message {message.pk}" in detail

    def test_filing_switched_to_ask_on_the_dial_starts_no_worker_and_the_deploy_check_is_red(self) -> None:
        _the_deploy_runs()
        call_command("approval_dial", "set", OWNER_MESSAGE_FILING, "ask", stdout=StringIO())
        message = _admin_writes_in_slack()

        assert _followup_pass().get("filing", []) == []

        assert not filing_workers_of(message.pk).exists()
        state, detail = owner_message_filing_verdict()
        assert state is State.RED
        assert "approval dial" in detail


def test_the_server_a_filing_worker_launches_offers_the_slack_read_its_brief_names() -> None:
    flags = serve_flags_for_phase(FILING_PHASE)
    assert "--read-only" in flags
    assert "--colleague" not in flags
    with (
        patch.dict("os.environ", {"T3_AGENT_MAILBOX_SOCKET": "/tmp/missing.sock", "T3_AGENT_MAILBOX_TOKEN": "t"}),
        patch("teatree.mcp.server.get_all_overlays", return_value={}),
        patch("teatree.mcp.server._required_services", return_value=frozenset({Service.SLACK})),
    ):
        server = build_server(read_only=True)
    worker = Caller("task:1", AskerLevel.COLLEAGUE, CallerKind.RUN, "run grant")

    assert "slack_thread_replies" in {tool.name for tool in asyncio.run(server.list_tools())}
    assert listed_to(worker, TOOL_ACCESS["slack_thread_replies"])

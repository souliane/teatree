"""Every run's MCP requests are served by the worker's one server, and no run ever sees another's identity or place.

Real bridge, real socket, real descriptors and JSON-RPC, as a slot's ``mcp-bridge`` hands them over. The runs differ in
task, serve flags, overlay pin, mailbox, checkout and environment, and are held inside a tool at the same moment.
"""

import asyncio
import itertools
import json
import os
import select
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Generator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import patch

import pytest
from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from django.test import TransactionTestCase

from teatree.agent_sandbox import child, protocol
from teatree.agent_sandbox.grants import GrantScope
from teatree.agents.live_control import LiveTask
from teatree.agents.live_delivery import MAILBOX_AUTH_ENV, MAILBOX_SOCKET_ENV
from teatree.agents.live_mailbox import LiveMailboxBroker
from teatree.backends.slack import http as slack_http
from teatree.backends.slack.http import SlackHttpClient
from teatree.core.cleanup import process_table
from teatree.core.gates.run_step_gate import StepName
from teatree.core.invocation_cwd import invocation_cwd
from teatree.core.issue_hygiene import CloseOutcome
from teatree.core.live_runs import checkouts_of_runs
from teatree.core.mcp_tool_group import ToolAccess
from teatree.core.models import (
    DeferredQuestion,
    DeferredQuestionAudit,
    McpCallAudit,
    OperatorIdentity,
    Session,
    Task,
    ThreadBinding,
    Ticket,
)
from teatree.core.worktree.occupancy import occupancy_holder, occupy_ticket_checkout, task_holder_id
from teatree.mcp import search, services_slack
from teatree.mcp.access import TOOL_ACCESS, Caller, SubjectKind, bridged_run_caller, caller_refusal, current_caller
from teatree.mcp.agent_mailbox import MailboxClient
from teatree.mcp.bridged import serve_bridged_run
from teatree.mcp.in_process import SharedServer
from teatree.mcp.run_session import RunSession
from teatree.mcp.server import build_server
from teatree.types import AskerLevel
from teatree.utils.env import environ, getenv
from teatree.utils.overlay_pin import OVERLAY_NAME_ENV, pinned_overlay_name
from teatree.utils.run import run_allowed_to_fail, spawn
from tests._agent_sandbox_bridge_kit import Bridge, running_bridge
from tests._process_table_venue import this_process_in
from tests.factories import WorktreeFactory
from tests.teatree_backends.test_post_delete_edit_slack import (
    _REAL_GET,
    _REAL_POST_RESPONSE,
    BOT_ID,
    BOT_USER,
    FakeSlack,
)

WAIT_SECONDS = 90
#: What a child needs to be configured like the process serving it; the test bridge starts a run's from nothing else.
_SERVER_SETTINGS = (
    "HOME",
    "T3_DATA_DIR",
    "T3_CONTROL_DB_DIR",
    "XDG_DATA_HOME",
    "DJANGO_SETTINGS_MODULE",
    "FACTORY_CLONE_DIR",
)
#: A guard's reading in a process of its own, over a table shaped like a real one: the parent, which serves the runs,
#: has a descriptor on every checkout, and a reader that leaves its ancestors out never sees those.
_GUARD_IN_A_CHILD = """
import json, os, sys
from pathlib import Path
import django
django.setup()
from teatree.core.cleanup import process_table
me, server = str(os.getpid()), str(os.getppid())
root, checkouts = Path(sys.argv[1]), [Path(argument) for argument in sys.argv[2:]]
for pid, parent in ((me, server), (server, "0"), ("1", "0")):
    (root / pid / "fd").mkdir(parents=True)
    (root / pid / "stat").write_text(f"{pid} (reader) S {parent} 0 0")
    (root / pid / "cwd").symlink_to("/")
for number, checkout in enumerate(checkouts):
    (root / server / "fd" / str(number + 3)).symlink_to(checkout)
(root / "self").symlink_to(me)
process_table._HOST_PROC_ROOT = root
seen = {}
for name, leaves_ancestors_out in (("ancestors_left_out", True), ("every_process", False)):
    table = process_table.read_process_table(exclude_ancestors=leaves_ancestors_out)
    assert table.usable, table.gaps
    seen[name] = [table.holds(checkout) for checkout in checkouts]
print(json.dumps(seen))
"""
_HOLDER = """
import sys, time
from pathlib import Path
import django
django.setup()
from teatree.core.live_runs import standing_in
with standing_in(Path(sys.argv[1]), task_id=1):
    print("standing", flush=True)
    time.sleep(600)
"""
_COORDINATOR_TOOLS = {
    "task_fail",
    "gitlab_issue_close",
    "pr_create",
    "question_answer",
    "question_reopen",
    "question_dismiss",
    "ticket_add_repos",
    "task_create",
    "ticket_transition",
    "ticket_get",
    "pr_for_ticket",
    "task_list",
    "worktree_status",
}
_RECORD_SUBJECTS = {
    SubjectKind.TICKET,
    SubjectKind.TASK,
    SubjectKind.WORKTREE,
    SubjectKind.ISSUE,
    SubjectKind.QUESTION,
}
#: A step a coordinating run may name, so that only the record decides what a tool reaches.
_A_COORDINATORS_STEP = {StepName.PHASE: "coordinating", StepName.TRANSITION: "put_on_hold"}
_CHILD_VIEW = (
    "import json, os; print(json.dumps({'cwd': os.getcwd(), 'mark': os.environ.get('RUN_MARK', ''), "
    f"'pin': os.environ.get('{OVERLAY_NAME_ENV}', ''), 'mailbox': os.environ.get('{MAILBOX_AUTH_ENV}', '')}}))"
)


class _SlotRun:
    """What a slot's ``mcp-bridge`` does: hand the bridge three descriptors on a run token, then speak JSON-RPC."""

    def __init__(self, bridge: Bridge, token: str, checkout: Path) -> None:
        self.token, self.checkout = token, checkout
        stdin_read, self._stdin = os.pipe()
        self._stdout, stdout_write = os.pipe()
        self._stderr, stderr_write = os.pipe()
        self.conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.conn.settimeout(WAIT_SECONDS)
        self.conn.connect(str(bridge.root / "bridge.sock"))
        request = {"token": token, "kind": "mcp", "argv": [], "cwd": str(checkout), "env": {}}
        protocol.send_frame(self.conn, request, fds=[stdin_read, stdout_write, stderr_write])
        protocol.close_all([stdin_read, stdout_write, stderr_write])
        self._buffer = b""
        self._ids = itertools.count(1)
        self._open = {self._stdin, self._stdout, self._stderr}
        self.instructions = ""

    def _send(self, message: dict[str, Any]) -> None:
        os.write(self._stdin, json.dumps({"jsonrpc": "2.0", **message}).encode() + b"\n")

    def _line(self) -> bytes:
        deadline = time.monotonic() + WAIT_SECONDS
        while b"\n" not in self._buffer:
            ready = select.select([self._stdout], [], [], max(0.0, deadline - time.monotonic()))[0]
            chunk = os.read(self._stdout, 65536) if ready else b""
            if not chunk:
                os.set_blocking(self._stderr, False)
                msg = f"no reply from the server: {os.read(self._stderr, 65536) if ready else b'(timed out)'!r}"
                raise AssertionError(msg)
            self._buffer += chunk
        line, _, self._buffer = self._buffer.partition(b"\n")
        return line

    def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        identifier = next(self._ids)
        self._send({"id": identifier, "method": method, "params": params})
        while True:
            reply = json.loads(self._line())
            if reply.get("id") == identifier:
                assert "error" not in reply, reply
                return reply["result"]

    def initialize(self) -> "_SlotRun":
        client = {"name": "slot", "version": "1"}
        hello = {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": client}
        self.instructions = self.request("initialize", hello).get("instructions", "")
        self._send({"method": "notifications/initialized"})
        return self

    def tools(self) -> set[str]:
        return {tool["name"] for tool in self.request("tools/list", {})["tools"]}

    def call(self, name: str, /, **arguments: object) -> tuple[bool, str, Any]:
        result = self.request("tools/call", {"name": name, "arguments": arguments})
        text = " ".join(block.get("text", "") for block in result.get("content", []))
        return bool(result.get("isError")), text, result.get("structuredContent")

    def start_a_call_without_waiting(self, name: str) -> None:
        self._send({"id": next(self._ids), "method": "tools/call", "params": {"name": name, "arguments": {}}})

    def close_input(self) -> None:
        self._close(self._stdin)

    def exit_frame(self) -> protocol.Frame:
        return protocol.recv_frame(self.conn)[0]

    def _close(self, descriptor: int) -> None:
        if descriptor in self._open:
            self._open.remove(descriptor)
            os.close(descriptor)

    def end(self) -> None:
        for descriptor in tuple(self._open):
            self._close(descriptor)
        self.conn.close()


def _mailbox_of(task_id: int) -> dict[str, str]:
    return {MAILBOX_SOCKET_ENV: f"/run/mailbox-{task_id}.sock", MAILBOX_AUTH_ENV: f"key-of-{task_id}"}


def _production_settings_environment() -> dict[str, str]:
    return {**environ(), "DJANGO_SETTINGS_MODULE": "teatree.settings"}


def _a_guard_in_a_child(*checkouts: Path) -> dict[str, list[bool]]:
    with TemporaryDirectory(prefix="proc") as table:
        arguments = [sys.executable, "-c", _GUARD_IN_A_CHILD, table, *map(str, checkouts)]
        read = run_allowed_to_fail(
            arguments, env=_production_settings_environment(), expected_codes=None, timeout=WAIT_SECONDS
        )
    assert read.returncode == 0, read.stderr
    return json.loads(read.stdout.splitlines()[-1])


@contextmanager
def _a_table_showing_nobody_at_work() -> Generator[None]:
    """A readable process table with no process in any checkout, so only a live run's record can hold one."""
    with TemporaryDirectory(prefix="proc") as table:
        root = Path(table)
        this_process_in(root)
        (root / "1").mkdir()
        (root / "1" / "cwd").symlink_to("/")
        with patch.object(process_table, "_HOST_PROC_ROOT", root):
            yield


def _no_run_is_live() -> bool:
    return not checkouts_of_runs(ancestors_left_out=False)


def _eventually(condition: Callable[[], bool]) -> bool:
    deadline = time.monotonic() + WAIT_SECONDS
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.05)
    return False


@pytest.mark.usefixtures("factory_scene")
class TestOneServerPerWorker(TransactionTestCase):
    def setUp(self) -> None:
        self.tickets = [Ticket.objects.create() for _ in range(3)]
        self.tasks = [
            Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket)) for ticket in self.tickets
        ]
        self.mailboxes = {task.pk: _mailbox_of(task.pk) for task in self.tasks[:2]}
        server = patch.object(SharedServer, "_server", None)
        server.start()
        self.addCleanup(server.stop)

    def _bound(self, task_id: int) -> dict[str, str]:
        return self.mailboxes.get(task_id, {})

    @contextmanager
    def _bridge(self) -> Generator[Bridge]:
        worker = {name: os.environ[name] for name in _SERVER_SETTINGS if name in os.environ}
        worker |= {"RUN_MARK": "the-worker", MAILBOX_SOCKET_ENV: "/run/worker.sock", MAILBOX_AUTH_ENV: "worker-key"}
        with running_bridge(worker_env=worker, serve_mcp=serve_bridged_run, mailbox_env=self._bound) as bridge:
            yield bridge

    @contextmanager
    def _run(self, bridge: Bridge, index: int, *flags: str) -> Generator[_SlotRun]:
        task = self.tasks[index]
        checkout = bridge.root / "workspaces" / f"checkout-{index}"
        checkout.mkdir(parents=True, exist_ok=True)
        token = bridge.grants.mint(
            task_id=task.pk,
            mcp_flags=flags,
            lifetime_seconds=600,
            env={OVERLAY_NAME_ENV: f"overlay-{index}", "RUN_MARK": f"run-{index}"},
            scope=GrantScope((str(task.ticket.pk),), "coding"),
        )
        run = _SlotRun(bridge, token, checkout)
        try:
            yield run.initialize()
        finally:
            run.end()

    def test_two_users_edit_only_their_own_bot_messages_on_the_shared_server(self) -> None:
        slack = FakeSlack()
        roots, replies = ("201.0", "202.0"), ("201.1", "202.1")
        for index, task in enumerate(self.tasks[:2]):
            user = get_user_model().objects.create_user(username=f"user-{index}")
            OperatorIdentity.objects.create(user=user, platform="gitlab", handle=f"user-{index}")
            OperatorIdentity.objects.create(user=user, platform="slack", handle=f"U_{index}")
            task.ticket.requested_by = f"slack:U_{index}"
            task.ticket.overlay = f"overlay-{index}"
            task.ticket.save(update_fields=["requested_by", "overlay"])
            ThreadBinding.bind(ticket=task.ticket, channel="D_OWNER", thread_ts=roots[index])
            slack.messages[roots[index]] = {"ts": roots[index], "user": f"U_{index}", "text": "Help."}
            slack.messages[replies[index]] = {
                "ts": replies[index],
                "thread_ts": roots[index],
                "text": "Original.",
                "user": BOT_USER,
                "bot_id": BOT_ID,
            }
        entered = threading.Barrier(2, timeout=WAIT_SECONDS)
        edit = services_slack._slack_edit

        async def together(channel: str, ts: str, text: str, thread_ts: str = "") -> dict[str, Any]:
            await asyncio.to_thread(entered.wait)
            return await edit(channel, ts, text, thread_ts)

        flags = ("--colleague", "--read-only", "--allow-write", "slack_edit")
        with (
            patch.object(services_slack, "_slack_edit", together),
            patch.object(services_slack, "_client", return_value=slack.backend),
            patch.object(SlackHttpClient, "_post_response", _REAL_POST_RESPONSE),
            patch.object(SlackHttpClient, "get", _REAL_GET),
            patch.object(slack_http.httpx, "post", side_effect=slack.respond),
            patch.object(slack_http.httpx, "get", side_effect=slack.respond),
            self._bridge() as bridge,
            self._run(bridge, 0, *flags) as first,
            self._run(bridge, 1, *flags) as second,
            ThreadPoolExecutor(max_workers=2) as pool,
        ):

            def change(run: _SlotRun, index: int, *, other: bool = False) -> tuple[bool, str, dict[str, Any]]:
                target = 1 - index if other else index
                return run.call(
                    "slack_edit",
                    channel="D_OWNER",
                    ts=replies[target],
                    text=f"Corrected by {index}.",
                    thread_ts=roots[target],
                )

            own = [pool.submit(change, run, index) for index, run in enumerate((first, second))]
            own_results = [future.result(timeout=WAIT_SECONDS) for future in own]
            cross = [pool.submit(change, run, index, other=True) for index, run in enumerate((first, second))]
            cross_results = [future.result(timeout=WAIT_SECONDS) for future in cross]
        assert all(not failed and result["ok"] for failed, _, result in own_results), own_results
        assert all(not failed and not result["ok"] for failed, _, result in cross_results), cross_results
        assert [slack.messages[ts]["text"] for ts in replies] == ["Corrected by 0.", "Corrected by 1."]

    def test_withheld_writes_are_refused_even_when_the_run_otherwise_allows_them(self) -> None:
        with self._bridge() as bridge, self._run(bridge, 0, "--withhold-write", "slack_edit") as run:
            assert "slack_edit" not in run.tools()
            failed, reason, _ = run.call("slack_edit", channel="D_OWNER", ts="201.1", text="Must not change.")
        assert failed
        assert "not a tool this run was given" in reason

    def test_every_run_is_served_by_the_one_server_and_none_gets_a_process_of_its_own(self) -> None:
        no_process = AssertionError("a run's MCP request started a process of its own")
        with (
            patch.object(child, "spawn", side_effect=no_process) as spawned,
            patch("teatree.mcp.in_process.build_server", wraps=build_server) as built,
            self._bridge() as bridge,
            self._run(bridge, 0) as first,
            self._run(bridge, 1) as second,
            self._run(bridge, 2, "--read-only") as third,
        ):
            listings = [run.tools() for run in (first, second, third)]
            for run in (first, second, third):
                run.close_input()
            ended = [run.exit_frame() for run in (first, second, third)]
            assert _eventually(_no_run_is_live)

        assert built.call_count == 1
        assert spawned.call_count == 0
        assert all("ticket_get" in listing for listing in listings)
        assert ended == [{"exit": 0}] * 3

    def test_two_runs_inside_a_tool_at_once_each_see_only_themselves(self) -> None:
        both_inside, both_looked = (
            threading.Barrier(2, timeout=WAIT_SECONDS),
            threading.Barrier(2, timeout=WAIT_SECONDS),
        )

        def what_this_run_sees(**_filters: object) -> list[dict[str, Any]]:
            both_inside.wait()
            mailbox = MailboxClient.from_env()
            started = run_allowed_to_fail([sys.executable, "-c", _CHILD_VIEW])
            seen = {
                "caller": current_caller().key,
                "overlay": pinned_overlay_name(),
                "checkout": str(invocation_cwd()),
                "mailbox": "" if mailbox is None else mailbox.token,
                "mark": getenv("RUN_MARK"),
                "child": json.loads(started.stdout),
                "sees_occupied": [str(checkout) for checkout in checkouts_of_runs(ancestors_left_out=False)],
            }
            both_looked.wait()
            return [seen]

        process_before = (dict(os.environ), Path.cwd())
        with (
            patch.object(search, "ticket_list", what_this_run_sees),
            self._bridge() as bridge,
            self._run(bridge, 0) as writer,
            self._run(bridge, 1, "--read-only") as reader,
        ):
            listed = {"writer": writer.tools(), "reader": reader.tools()}
            with ThreadPoolExecutor(max_workers=2) as slots:
                answers = list(slots.map(lambda run: run.call("ticket_list"), (writer, reader)))
            refused = reader.call("pr_create", ticket=str(self.tickets[1].pk))
            checkouts = [str(writer.checkout.resolve()), str(reader.checkout.resolve())]

        for index, (failed, text, structured) in enumerate(answers):
            assert not failed, text
            [seen] = structured["result"]
            task = self.tasks[index].pk
            assert seen == {
                "caller": f"task:{task}",
                "overlay": f"overlay-{index}",
                "checkout": checkouts[index],
                "mailbox": f"key-of-{task}",
                "mark": f"run-{index}",
                "child": {
                    "cwd": checkouts[index],
                    "mark": f"run-{index}",
                    "pin": f"overlay-{index}",
                    "mailbox": f"key-of-{task}",
                },
                "sees_occupied": [checkouts[1 - index]],
            }
        assert "pr_create" in listed["writer"]
        assert "pr_create" not in listed["reader"]
        assert refused[0]
        assert "pr_create is not a tool this run was given." in refused[1]
        assert (dict(os.environ), Path.cwd()) == process_before

    def test_a_run_calls_as_its_own_task_and_ticket_only(self) -> None:
        own, other = str(self.tickets[0].pk), str(self.tickets[1].pk)
        with self._bridge() as bridge, self._run(bridge, 0) as run:
            allowed = run.call("ticket_get", ticket=own)
            refused = run.call("ticket_get", ticket=other)

        assert not allowed[0], allowed[1]
        assert refused[0]
        assert f"ticket {other} is not on this run" in refused[1]
        rows = McpCallAudit.objects.filter(tool="ticket_get").order_by("pk")
        assert [(row.caller_key, row.outcome) for row in rows] == [
            (f"task:{self.tasks[0].pk}", McpCallAudit.Outcome.OK),
            (f"task:{self.tasks[0].pk}", McpCallAudit.Outcome.REFUSED),
        ]

    def _join_mailbox(self, broker: LiveMailboxBroker, index: int) -> str:
        task = self.tasks[index]
        identity = broker.register(
            room=str(task.ticket.pk),
            harness="claude_sdk",
            label=f"run {index}",
            task=LiveTask(pk=task.pk, ticket=task.ticket.pk, phase="coding", harness="claude_sdk", model="m"),
        )
        self.mailboxes[task.pk] = identity.mcp_env()
        return identity.address

    def test_each_run_reaches_the_mailbox_as_itself_and_a_run_with_none_as_nobody(self) -> None:
        with (
            TemporaryDirectory(prefix="mb", dir="/tmp") as sockets,  # a unix socket path must stay short
            LiveMailboxBroker(runtime_dir=Path(sockets)) as broker,
        ):
            addresses = [self._join_mailbox(broker, index) for index in (0, 1)]
            with (
                self._bridge() as bridge,
                self._run(bridge, 0) as first,
                self._run(bridge, 1) as second,
                self._run(bridge, 2) as unbound,
            ):
                themselves = [run.call("agent_mailbox_self") for run in (first, second)]
                sent = second.call(
                    "agent_mailbox_send", to=addresses[0], text="from run 1", key="one", timeout_seconds=1
                )
                inbox = first.call("agent_mailbox_inbox")
                with_one, without_one = first.tools(), unbound.tools()
                asked = unbound.call("agent_mailbox_peers")
                escalated = unbound.call("escalate", kind="internal", message="who am I?")
                started = unbound.call("ticket_start", tickets=["1"])

        assert [structured["address"] for _failed, _text, structured in themselves] == addresses
        assert not sent[0], sent[1]
        assert [(row["text"], row["from"]) for row in inbox[2]["messages"]] == [("from run 1", addresses[1])]
        assert {"agent_mailbox_self", "agent_mailbox_send", "agent_mailbox_wait"} <= with_one
        assert not any(name.startswith("agent_mailbox_") for name in without_one)
        assert "agent_mailbox_peers is not a tool this run was given." in asked[1]
        assert "escalate is for a task bound to a live mailbox" in escalated[1]
        assert "bound to no coordinator run" in started[1]
        assert "agent_mailbox" in first.instructions
        assert "agent_mailbox" not in unbound.instructions

    def test_a_bridge_given_no_mcp_service_refuses_the_request(self) -> None:
        with running_bridge(serve_mcp=None) as bridge:
            answered = bridge.client(bridge.token(), "mcp")

        assert answered.returncode != 0
        assert "serves no MCP server" in answered.stderr

    def test_a_revoked_grant_calls_nothing_and_a_dropped_or_stopped_session_ends(self) -> None:
        with self._bridge() as bridge:
            with self._run(bridge, 0) as revoked:
                bridge.grants.revoke(revoked.token)
                after_revocation = revoked.call("ticket_list")
                listed_after = revoked.tools()
                revoked.conn.close()
                assert _eventually(_no_run_is_live), "a dropped connection left its session running"
            with self._run(bridge, 1) as running:
                assert running.tools()
                bridge.server.stop()
                stopped = running.exit_frame()

        assert after_revocation[0]
        assert "grant is over" in after_revocation[1]
        assert listed_after == set()
        assert stopped == {"exit": 0}
        assert _eventually(_no_run_is_live)

    def test_a_guard_in_any_process_finds_a_served_run_in_its_checkout_except_its_own(self) -> None:
        checkouts: list[Path] = []
        from_the_first_run: dict[str, list[bool]] = {}

        def a_call_that_starts_a_guard(**_filters: object) -> list[dict[str, Any]]:
            from_the_first_run.update(_a_guard_in_a_child(*checkouts))
            return []

        with (
            patch.object(search, "ticket_list", a_call_that_starts_a_guard),
            self._bridge() as bridge,
            self._run(bridge, 0) as first,
            self._run(bridge, 1) as second,
        ):
            checkouts.extend([first.checkout.resolve(), second.checkout.resolve()])
            failed, text, _structured = first.call("ticket_list")
            from_no_run = _a_guard_in_a_child(*checkouts)

        assert not failed, text
        assert from_no_run == {"ancestors_left_out": [True, True], "every_process": [True, True]}
        assert from_the_first_run == {"ancestors_left_out": [False, True], "every_process": [True, True]}

    def test_a_run_whose_serving_process_is_killed_holds_no_checkout(self) -> None:
        with TemporaryDirectory(prefix="held") as checkout:
            holder = spawn(
                [sys.executable, "-c", _HOLDER, checkout],
                env=_production_settings_environment(),
                stdout=subprocess.PIPE,
            )
            try:
                assert holder.stdout is not None
                assert holder.stdout.readline().strip() == "standing"
                while_it_lives = checkouts_of_runs(ancestors_left_out=True)
            finally:
                holder.kill()
                holder.communicate(timeout=WAIT_SECONDS)
            once_killed = checkouts_of_runs(ancestors_left_out=True)

        assert while_it_lives == (Path(checkout),)
        assert once_killed == ()

    def test_a_runs_exit_waits_for_its_closing_session_before_it_releases_the_checkout(self) -> None:
        inside = threading.Event()

        def a_call_still_running_when_the_harness_leaves(**_filters: object) -> list[dict[str, Any]]:
            inside.set()
            time.sleep(1)
            return []

        task = self.tasks[0]
        with (
            patch.object(search, "ticket_list", a_call_still_running_when_the_harness_leaves),
            _a_table_showing_nobody_at_work(),
            self._bridge() as bridge,
            self._run(bridge, 0) as run,
        ):
            worktree = WorktreeFactory(ticket=task.ticket, extra={"worktree_path": str(run.checkout)})
            with occupy_ticket_checkout(task.ticket, holder=task_holder_id(task), holder_session="s1"):
                Task.objects.filter(pk=task.pk).update(status=Task.Status.FAILED)
                run.start_a_call_without_waiting("ticket_list")
                assert inside.wait(WAIT_SECONDS)
                run.conn.close()
            worktree.refresh_from_db()

        assert occupancy_holder(worktree) is None

    def test_a_coordinating_run_goes_beyond_its_own_records_with_its_listed_tools_alone(self) -> None:
        ordinary_task, other_task, coordinating_task = self.tasks
        self._record_coordinating(coordinating_task, asker=AskerLevel.ADMIN)
        refs = self._one_record_of_each_kind_on(other_task)
        issue, question_id = refs[SubjectKind.ISSUE], int(refs[SubjectKind.QUESTION])
        on_the_other_ticket = {
            "task_fail": {"task_id": other_task.pk, "reason": "superseded"},
            "pr_create": {"ticket": refs[SubjectKind.TICKET]},
            "gitlab_issue_close": {"issue_url": issue, "rationale": "done", "reason": "not_planned"},
            "question_answer": {"question_id": question_id, "text": "left"},
        }
        both_inside = threading.Barrier(2, timeout=WAIT_SECONDS)
        callers: dict[str, Caller] = {}

        def note_the_caller(**_filters: object) -> list[dict[str, Any]]:
            both_inside.wait()
            callers[current_caller().key] = current_caller()
            return []

        with (
            patch.object(search, "ticket_list", note_the_caller),
            patch("teatree.mcp.write_tools.run_command", return_value={"url": "the-pr"}) as pr_command,
            patch("teatree.mcp.services_forge._forge_client"),
            patch(
                "teatree.core.issue_hygiene.close_with_rationale",
                return_value=CloseOutcome("closed", issue),
            ) as close,
            self._bridge() as bridge,
            self._run(bridge, 2) as coordinating,
            self._run(bridge, 0) as ordinary,
        ):
            with ThreadPoolExecutor(max_workers=2) as slots:
                list(slots.map(lambda run: run.call("ticket_list"), (coordinating, ordinary)))
            held_to_its_own = {name: ordinary.call(name, **args) for name, args in on_the_other_ticket.items()}
            assert (pr_command.call_count, close.call_count) == (0, 0)
            assert Task.objects.get(pk=other_task.pk).status == Task.Status.PENDING
            done = {name: coordinating.call(name, **args) for name, args in on_the_other_ticket.items()}
            unlisted = coordinating.call("record_e2e_run", ticket=refs[SubjectKind.TICKET])
            bridge.grants.revoke(coordinating.token)
            revoked = coordinating.call("task_fail", task_id=ordinary_task.pk)
            listed_once_revoked = coordinating.tools()

        assert {name: refused for name, (refused, _text, _out) in held_to_its_own.items()} == dict.fromkeys(
            on_the_other_ticket, True
        )
        assert all("is not on this run" in text for _refused, text, _out in held_to_its_own.values())
        assert {name: text for name, (refused, text, _out) in done.items() if refused} == {}
        assert (pr_command.call_count, close.call_count) == (1, 1)
        assert Task.objects.get(pk=other_task.pk).status == Task.Status.FAILED
        assert DeferredQuestion.objects.get(pk=question_id).resolved_via == DeferredQuestion.ResolvedVia.AGENT
        coordinating_key = f"task:{coordinating_task.pk}"
        assert DeferredQuestionAudit.objects.get(question_id=question_id).resolver_id == coordinating_key
        assert set(McpCallAudit.objects.values_list("caller_key", flat=True)) == {
            coordinating_key,
            f"task:{ordinary_task.pk}",
        }
        assert unlisted[0]
        assert f"ticket {refs[SubjectKind.TICKET]} is not on this run" in unlisted[1]
        assert revoked[0]
        assert "grant is over" in revoked[1]
        assert listed_once_revoked == set()
        assert Task.objects.get(pk=ordinary_task.pk).status == Task.Status.PENDING
        self._assert_only_the_listed_tools_reach_beyond(callers, coordinating_task, ordinary_task, refs)

    def test_a_coordinating_task_that_records_no_admin_asker_reaches_nothing_beyond_its_own(self) -> None:
        _ordinary_task, other_task, coordinating_task = self.tasks
        reached: dict[str, tuple[bool, str]] = {}
        with self._bridge() as bridge:
            for asker in (None, AskerLevel.COLLEAGUE):
                self._record_coordinating(coordinating_task, asker=asker)
                with self._run(bridge, 2) as run:
                    refused, text, _structured = run.call("task_fail", task_id=other_task.pk)
                    reached[str(asker)] = (refused, text)

        assert {asker: refused for asker, (refused, _text) in reached.items()} == dict.fromkeys(reached, True), reached
        assert all(f"task {other_task.pk} is not on this run" in text for _refused, text in reached.values())
        assert Task.objects.get(pk=other_task.pk).status == Task.Status.PENDING

    def test_a_coordinating_runs_reach_is_read_from_its_task_on_every_call(self) -> None:
        ordinary_task, other_task, coordinating_task = self.tasks
        question = DeferredQuestion.record("Which way?")
        self._record_coordinating(coordinating_task, asker=AskerLevel.ADMIN)
        with self._bridge() as bridge, self._run(bridge, 2) as run:
            while_recorded = run.call("question_answer", question_id=question.pk, text="left")
            Task.objects.filter(pk=coordinating_task.pk).update(phase="coding")
            in_another_phase = run.call("task_fail", task_id=other_task.pk)
            self._record_coordinating(coordinating_task, asker=AskerLevel.COLLEAGUE)
            for_another_asker = run.call("task_fail", task_id=ordinary_task.pk)

        assert not while_recorded[0], while_recorded[1]
        assert in_another_phase[0], in_another_phase[1]
        assert for_another_asker[0], for_another_asker[1]
        statuses = {Task.objects.get(pk=task.pk).status for task in (ordinary_task, other_task)}
        assert statuses == {Task.Status.PENDING}

    def test_a_coordinating_run_answers_no_card_that_needs_the_owners_own_tap(self) -> None:
        _ordinary_task, _other_task, coordinating_task = self.tasks
        self._record_coordinating(coordinating_task, asker=AskerLevel.ADMIN)
        action_card = DeferredQuestion.objects.create(
            question="Carry it out?",
            audience=DeferredQuestion.Audience.INTERNAL,
            evidence={"action": {"kind": "void", "target": "a-target", "binding": "a-binding"}},
        )
        owner_card = DeferredQuestion.objects.create(
            question="Yours?", audience=DeferredQuestion.Audience.ADMIN_QUESTION
        )
        with self._bridge() as bridge, self._run(bridge, 2) as run:
            on_the_action_card = run.call("question_answer", question_id=action_card.pk, text="yes")
            on_the_owner_card = run.call("question_answer", question_id=owner_card.pk, text="yes")

        assert "an action card needs the owner's own tap" in on_the_action_card[1], on_the_action_card
        assert on_the_owner_card[2] is None or on_the_owner_card[2]["ok"] is False, on_the_owner_card
        for card in (action_card, owner_card):
            card.refresh_from_db()
            assert card.is_pending

    def _record_coordinating(self, task: Task, *, asker: AskerLevel | None) -> None:
        origin = {} if asker is None else {"asker_level": asker}
        Task.objects.filter(pk=task.pk).update(phase="coordinating", slack_origin=origin)

    def _one_record_of_each_kind_on(self, task: Task) -> dict[SubjectKind, str]:
        """A reference of every kind a tool can name, each to a record of *task*'s ticket (the question to none)."""
        ticket = task.ticket
        ticket.issue_url = "https://gitlab.com/example/project/-/issues/5"
        ticket.save(update_fields=["issue_url"])
        checkout = Path(self.enterContext(TemporaryDirectory(prefix="wt"))).resolve()
        WorktreeFactory(ticket=ticket, extra={"worktree_path": str(checkout)})
        return {
            SubjectKind.TICKET: str(ticket.pk),
            SubjectKind.TASK: str(task.pk),
            SubjectKind.WORKTREE: str(checkout),
            SubjectKind.ISSUE: ticket.issue_url,
            SubjectKind.QUESTION: str(DeferredQuestion.record("Which way?").pk),
        }

    def _assert_only_the_listed_tools_reach_beyond(
        self, callers: dict[str, Caller], coordinating_task: Task, ordinary_task: Task, refs: dict[SubjectKind, str]
    ) -> None:
        on_records = {tool: access for tool, access in TOOL_ACCESS.items() if access.subject_kind in _RECORD_SUBJECTS}

        def arguments_of(access: ToolAccess) -> dict[str, str]:
            step = {} if access.step_name is None else {str(access.step_name): _A_COORDINATORS_STEP[access.step_name]}
            return {access.argument: refs[access.subject_kind], **step}

        def reached_by(caller: Caller) -> set[str]:
            return {
                tool
                for tool, access in on_records.items()
                if not caller_refusal(caller, tool, access, arguments_of(access))
            }

        coordinating = callers[f"task:{coordinating_task.pk}"]
        assert len(on_records) > len(_COORDINATOR_TOOLS)
        # The control: every reference names a record, so only the list keeps a tool from reaching it.
        assert reached_by(replace(coordinating, tools_beyond_own=frozenset(on_records))) == set(on_records)
        assert reached_by(coordinating) == _COORDINATOR_TOOLS
        assert reached_by(callers[f"task:{ordinary_task.pk}"]) == set()
        for tool in _COORDINATOR_TOOLS:
            access = TOOL_ACCESS[tool]
            assert caller_refusal(coordinating, tool, access, {access.argument: "999999"}), tool
        assert reached_by(bridged_run_caller(coordinating_task.pk, colleague=True)) == set()
        in_process = async_to_sync(RunSession((), coordinating_task.pk).caller)()
        assert reached_by(in_process) == set()

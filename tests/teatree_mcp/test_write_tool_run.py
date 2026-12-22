"""A command-backed MCP write tool leaves the process streams alone: on ``t3 mcp serve`` stdout is the wire."""

import ast
import contextlib
import io
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import patch

import typer
from asgiref.sync import async_to_sync
from django.core.management.base import BaseCommand
from django.test import TestCase
from mcp.server.mcpserver.exceptions import ToolError

from teatree.backends.types import Service
from teatree.core.models import MergeClear, ReviewVerdict
from teatree.core.models.waiting_item import WaitingItem
from teatree.core.overlay import OverlayConfig
from teatree.core.overlay_loader import get_all_overlays
from teatree.mcp.server import build_server
from teatree.mcp.write_tool_run import STDIN_OVER_MCP, run_command
from tests._overlay_hooks import StubOverlay
from tests.conformance._src_tree import SRC_DIR, parsed_file

RUNNERS = frozenset({"run_command", "run_emitting_command"})
FALLBACK = "command failed (exit"
CLEARED_SLUG = "acme/widgets"
CLEARED_PR = 1
CLEARED_SHA = "a" * 40
UNKNOWN_PR = "https://github.com/acme/widgets/pull/999999"

#: The command each tool wraps, with arguments the command refuses.
REFUSED_CALLS: dict[tuple[str, ...], tuple[str, dict[str, Any]]] = {
    ("pr", "create"): ("pr_create", {"ticket": "999999"}),
    ("ticket", "merge"): ("pr_merge", {"clear_id": 999999}),
    ("ticket", "clear"): ("ticket_clear", {"pr_id": CLEARED_PR, "slug": CLEARED_SLUG, "reviewed_sha": CLEARED_SHA}),
    ("lifecycle", "visit-phase"): ("ticket_visit_phase", {"ticket": "999999", "phase": "coding"}),
    ("lifecycle", "record-e2e-run"): ("record_e2e_run", {"ticket": "999999"}),
    ("config_setting", "set"): ("config_setting_set", {"key": "no_such_setting", "value": "1"}),
    ("tasks", "create"): ("task_create", {"ticket": "999999", "phase": "coding", "reason": "x"}),
    ("questions", "answer"): ("question_answer", {"question_id": 999999, "text": "x"}),
    ("workspace", "teardown"): ("worktree_teardown", {"path": "/nonexistent/checkout"}),
    ("review_request_check",): ("review_request_check", {"mr_url": "not a url"}),
    ("review_request_post",): ("review_request_post", {"mr_url": "not a url", "approver": "x"}),
    ("questions", "record"): ("question_record", {"question": "Proceed?", "card": {"decision": "no_such_decision"}}),
    ("ticket", "transition"): ("ticket_transition", {"ticket_id": 999999, "transition": "no_such_transition"}),
    ("notify", "post"): ("notify_post", {"channel": "", "text": "x"}),
    ("pr", "post-test-plan"): ("pr_post_test_plan", {"mr_iid": 999999}),
    ("publish", "pr-title"): ("github_pr_update", {"pr_url": UNKNOWN_PR, "title": "x"}),
    ("publish", "pr-body"): ("github_pr_update", {"pr_url": UNKNOWN_PR, "body": "x"}),
}


def _command_key(call: ast.Call) -> tuple[str, ...]:
    literals = [arg.value for arg in call.args[:2] if isinstance(arg, ast.Constant) and isinstance(arg.value, str)]
    return tuple(literals[:1] + [name for name in literals[1:] if not name.startswith("-")])


def _commands_the_tools_run() -> set[tuple[str, ...]]:
    calls = (
        node
        for path in sorted(Path(SRC_DIR, "mcp").glob("*.py"))
        for node in ast.walk(parsed_file(path))
        if isinstance(node, ast.Call)
    )
    return {
        _command_key(call)
        for call in calls
        if isinstance(call.func, ast.Name) and call.func.id in RUNNERS and call.args
    }


@contextlib.contextmanager
def _process_streams() -> Iterator[tuple[io.StringIO, io.StringIO]]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        yield out, err


def _call_tool(tool: str, arguments: dict[str, Any]) -> str:
    try:
        return str(async_to_sync(build_server().call_tool)(tool, arguments))
    except ToolError as refused:
        return str(refused)


class _OnGithub(StubOverlay):
    def __init__(self) -> None:
        super().__init__()
        self.config = OverlayConfig(required_third_party_services=frozenset({Service.GITHUB}))


class _PrintsThroughTyperEcho(BaseCommand):
    def handle(self, *_args: object, **_options: object) -> None:
        typer.echo("a human line on the process stream")


class _RefusesOnItsOwnStdout(BaseCommand):
    def handle(self, *_args: object, **_options: object) -> None:
        self.stdout.write("refused: the clear is not live")
        raise SystemExit(2)


def _stub_command(command: BaseCommand) -> Any:
    return patch.multiple(
        "teatree.core.machine_output",
        get_commands=lambda: {"stub": "tests"},
        load_command_class=lambda _app, _name: command,
    )


class TestEveryCommandBackedToolLeavesTheProcessStreamsAlone(TestCase):
    def setUp(self) -> None:
        ReviewVerdict.objects.create(
            pr_id=CLEARED_PR,
            slug=CLEARED_SLUG,
            reviewed_sha=CLEARED_SHA,
            reviewer_identity="cold-reviewer",
            verdict=ReviewVerdict.Verdict.MERGE_SAFE,
            blast_class=MergeClear.BlastClass.LOGIC,
            gh_verify_result=MergeClear.VerifyResult.GREEN,
        )
        signed_in = patch("teatree.mcp.review_write_tools.current_identity", return_value="alice")
        signed_in.start()
        self.addCleanup(signed_in.stop)
        overlays = {**get_all_overlays(), "on-github": _OnGithub()}
        self.enterContext(patch("teatree.mcp.server.get_all_overlays", return_value=overlays))

    def test_each_command_a_tool_runs_has_a_refused_call_row(self) -> None:
        assert _commands_the_tools_run() == set(REFUSED_CALLS)

    def test_every_refused_call_reaches_a_registered_tool(self) -> None:
        registered = {tool.name for tool in async_to_sync(build_server().list_tools)()}
        assert {tool for tool, _ in REFUSED_CALLS.values()} <= registered

    def test_a_refused_call_writes_nothing_to_the_process_streams_and_carries_the_commands_text(self) -> None:
        for command, (tool, arguments) in REFUSED_CALLS.items():
            with self.subTest(tool=tool, command=" ".join(command)):
                with _process_streams() as (out, err):
                    outcome = _call_tool(tool, arguments)
                assert (out.getvalue(), err.getvalue()) == ("", "")
                assert outcome.strip()
                assert FALLBACK not in outcome

    def test_the_ticket_clear_row_passes_the_attestation_and_is_refused_by_the_command_itself(self) -> None:
        tool, arguments = REFUSED_CALLS["ticket", "clear"]
        assert "could not resolve the forge" in _call_tool(tool, arguments)

    def test_the_probe_turns_red_for_a_command_that_prints_through_typer_echo(self) -> None:
        with _stub_command(_PrintsThroughTyperEcho()), _process_streams() as (out, _err):
            run_command("stub")
        assert out.getvalue() == "a human line on the process stream\n"

    def test_a_refusal_written_to_the_commands_stdout_reaches_the_tool_error(self) -> None:
        with (
            _stub_command(_RefusesOnItsOwnStdout()),
            self.assertRaisesMessage(ToolError, "refused: the clear is not live"),
        ):
            run_command("stub")


class TestADashTextNeverReadsTheWire(TestCase):
    def test_only_a_dash_value_is_refused_before_the_command_runs(self) -> None:
        refused = [
            (("waiting", "add", "-"), {}),
            (("ticket", "transition", "1", "--reason=-"), {}),
            (("ticket", "transition", "1"), {"reason": "-"}),
        ]
        for args, kwargs in refused:
            wire = io.StringIO('{"jsonrpc": "2.0", "id": 7}')
            with patch("sys.stdin", wire), self.assertRaisesMessage(ToolError, STDIN_OVER_MCP):
                run_command(*args, **kwargs)
            assert wire.read() == '{"jsonrpc": "2.0", "id": 7}'
        run_command("waiting", "add", "deploy at 10 - 11")
        assert list(WaitingItem.objects.values_list("text", flat=True)) == ["deploy at 10 - 11"]

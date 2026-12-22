"""The router's command line and the hook payload it reads from stdin."""

import json
from dataclasses import asdict
from unittest.mock import Mock, patch

import pytest

from hooks.scripts import hook_context, hook_router, pretooluse_deny, router_args
from hooks.scripts.foreign_branch_push_heredoc import heredoc_executor
from hooks.scripts.foreign_branch_push_shell import flatten_command
from hooks.scripts.hook_context import FILE_PATH_TOOLS
from hooks.scripts.router_args import parse_args, read_input


def test_the_file_path_tools_are_edit_and_write() -> None:
    assert {"Edit", "Write"} == FILE_PATH_TOOLS


def test_parse_event_argument() -> None:
    with patch("sys.argv", ["hook_router.py", "--event", "PreToolUse"]):
        assert parse_args().event == "PreToolUse"


def test_read_input_preserves_json_and_bad_input_behavior() -> None:
    with patch("sys.stdin.read", return_value='{"event":"PreToolUse"}'):
        assert read_input() == {"event": "PreToolUse"}
    with patch("sys.stdin.read", return_value="{"):
        assert read_input() == {}


def test_the_foreign_branch_screen_reads_the_same_heredoc_boundary() -> None:
    flat = flatten_command('cat <<"A\\"B"\none\nA"B\nprintf next')
    assert not flat.unparsable
    assert [body.body for body in flat.heredocs] == ["one"]
    assert ("printf", "next") in flat.segments


def test_foreign_branch_reader_retains_document_pipeline() -> None:
    flat = flatten_command("cat <<'DOC' | sh -s; printf next\nplain text\nDOC\n")

    assert not flat.unparsable
    (document,) = flat.heredocs
    assert document.consumer == ("cat",)
    assert asdict(document).get("piped_to") == (("sh", "-s"),)


def test_shell_script_wrapper_preserves_document_input_for_its_inner_shell() -> None:
    assert heredoc_executor(("sh", "-c", "sh -s")) == "sh"


@pytest.mark.parametrize("error", [ImportError, SyntaxError])
def test_missing_reader_emits_a_structured_refusal_before_dispatch(
    error: type[Exception], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    event = "PreToolUse"
    payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": "printf sample"}})
    handler = Mock()
    monkeypatch.setattr("sys.argv", ["hook_router.py", "--event", event])
    monkeypatch.setenv("CLAUDE_AGENT_SDK_VERSION", "0.1.0")
    monkeypatch.setattr(hook_context, "CURRENT_EVENT", "")
    monkeypatch.setattr(hook_context, "CURRENT_DATA", {})
    with (
        patch.object(router_args, "import_module", side_effect=error),
        patch("sys.stdin.read", return_value=payload),
        patch.dict(hook_router._HANDLERS, {event: [router_args.handle_refuse_unreadable_command, handler]}),
        pytest.raises(SystemExit, match=r"^2$"),
    ):
        hook_router.main()
    response = json.loads(capsys.readouterr().out)["hookSpecificOutput"]
    assert response["permissionDecision"] == "deny"
    assert response["permissionDecisionReason"].startswith("Unreadable shell command:")
    handler.assert_not_called()


def test_unreadable_input_stops_the_router_before_any_handler(monkeypatch: pytest.MonkeyPatch) -> None:
    event = "PreToolUse"
    payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": r"printf $'\cß'"}})
    handler = Mock()
    monkeypatch.setattr("sys.argv", ["hook_router.py", "--event", event])
    monkeypatch.setenv("CLAUDE_AGENT_SDK_VERSION", "0.1.0")
    monkeypatch.setattr(hook_context, "CURRENT_EVENT", "")
    monkeypatch.setattr(hook_context, "CURRENT_DATA", {})
    with (
        patch("sys.stdin.read", return_value=payload),
        patch.object(pretooluse_deny, "emit_pretooluse_deny", return_value=True) as deny,
        patch.dict(hook_router._HANDLERS, {event: [router_args.handle_refuse_unreadable_command, handler]}),
    ):
        with pytest.raises(SystemExit, match=r"^2$"):
            hook_router.main()
        deny.assert_called_once()
    handler.assert_not_called()

# test-path: cross-cutting
# Exercises the hooks/scripts/whole_tree_discard_guard.py PreToolUse handler wired into
# hook_router.py, so it spans packages.
"""``git reset --hard`` and a deleting ``git clean`` are refused before they run, in any checkout.

The main-clone guard already refuses ``reset --hard`` in a registered main clone. A linked
worktree holds an agent's uncommitted work just the same, so the registered chain refuses both
discards everywhere, and an audited escape still lets one through.
"""

import json
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import pytest

import hooks.scripts.hook_router as router
from hooks.scripts import whole_tree_discard_guard
from tests._gate_escape_audit import audited_escape
from tests._git_repo import make_git_repo, run_git


def _bash_event(command: str, cwd: str = "") -> dict:
    event = {"session_id": "sess-discard", "tool_name": "Bash", "tool_input": {"command": command}}
    return {**event, "cwd": cwd} if cwd else event


def _run(command: str, cwd: str = "") -> tuple[bool, dict | None]:
    buf = StringIO()
    with patch("sys.stdout", buf):
        blocked = whole_tree_discard_guard.handle_block_whole_tree_discard(_bash_event(command, cwd))
    raw = buf.getvalue().strip()
    return blocked, (json.loads(raw) if raw else None)


def _chain_denies(command: str) -> bool:
    buf = StringIO()
    with patch("sys.stdout", buf):
        return any(handler(_bash_event(command)) for handler in router._HANDLERS["PreToolUse"])


@pytest.mark.parametrize("command", ["git reset --hard origin/main", "git clean -fd"])
def test_the_registered_chain_refuses_a_whole_tree_discard(command: str) -> None:
    assert _chain_denies(command) is True


@pytest.mark.parametrize("command", ["git reset --keep origin/main", "git clean -n"])
def test_the_safe_forms_pass_the_whole_chain(command: str) -> None:
    assert _chain_denies(command) is False


def test_the_deny_names_the_safe_forms() -> None:
    blocked, payload = _run("git reset --hard")
    assert blocked is True
    assert payload is not None
    assert "git reset --keep" in json.dumps(payload)


def test_a_detection_that_fails_refuses_the_command_naming_the_failure() -> None:
    from teatree.hooks import whole_tree_discard_detect

    with patch.object(whole_tree_discard_detect, "whole_tree_discard_deny_reason", side_effect=RecursionError):
        blocked, payload = _run("git reset --hard")

    assert blocked is True
    assert payload is not None
    assert "RecursionError" in json.dumps(payload)


def test_an_alias_of_the_checkout_that_discards_is_refused_and_one_that_does_not_passes(tmp_path: Path) -> None:
    repo = make_git_repo(tmp_path / "wt")
    run_git(repo, "config", "alias.wipe", "reset --hard")
    run_git(repo, "config", "alias.st", "status --short")

    assert _run("git wipe", str(repo))[0] is True
    assert _run("git st", str(repo))[0] is False
    assert _run("git wipe", str(tmp_path))[0] is False


def test_an_alias_whose_config_cannot_be_read_is_refused(tmp_path: Path) -> None:
    repo = make_git_repo(tmp_path / "wt")
    (repo / ".git" / "config").write_text("[alias\n\twipe = reset --hard\n", encoding="utf-8")

    blocked, payload = _run("git wipe", str(repo))

    assert blocked is True
    assert "could not be read" in json.dumps(payload)


def test_a_checkout_named_from_home_is_read_and_one_named_by_a_variable_passes_plain_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_git_repo(tmp_path / "wt")
    run_git(repo, "config", "alias.wipe", "reset --hard")
    monkeypatch.setenv("HOME", str(tmp_path))

    assert _run("git -C ~/wt wipe", str(tmp_path))[0] is True
    assert _run('git -C "$WT" lfs ls-files', str(repo))[0] is False
    assert _run("git -C ~/nowhere frobnicate --stat", str(tmp_path))[0] is False
    (tmp_path / ".gitconfig").write_text("[alias]\n\tgwipe = reset --hard\n", encoding="utf-8")
    monkeypatch.delenv("GIT_CONFIG_GLOBAL", raising=False)
    assert _run('git -C "$WT" gwipe', str(repo))[0] is True


def test_a_non_bash_tool_is_ignored() -> None:
    event = {"session_id": "sess-discard", "tool_name": "Edit", "tool_input": {"file_path": "x.py"}}
    with patch("sys.stdout", StringIO()):
        assert whole_tree_discard_guard.handle_block_whole_tree_discard(event) is False


def test_an_audited_token_allows_once_recorded() -> None:
    command = "git reset --hard origin/main # [gate-escape:whole_tree_discard: throwaway scratch branch]"
    with audited_escape(_bash_event(command)) as requests:
        blocked, payload = _run(command)
    assert blocked is False
    assert payload is None
    assert [request["gate"] for request in requests] == ["whole_tree_discard"]

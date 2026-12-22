"""The direct-command gate: one module identity, on the PreToolUse chain, importable without Django.

Which commands it refuses is tested in DCG_TESTS.
These tests hold what the hook process relies on:

* ``hooks.scripts.direct_command_guard`` is one module object, so a helper patched here is the one the hook runs;
* the router runs ``handle_block_direct_commands`` on every PreToolUse call;
* the deny writer is defined once, in ``pretooluse_deny``;
* the module imports without Django: the live hook is a bare ``python3`` process with none configured.
"""
# test-path: cross-cutting — drives hooks/scripts; teatree.hooks holds the patterns it shares.

import json
import subprocess
import sys
from pathlib import Path

import pytest

import hooks.scripts.direct_command_guard as dcg
import hooks.scripts.hook_router as router
from hooks.scripts import pretooluse_deny
from teatree.hooks import git_bypass_detect

_SCRIPTS_DIR = Path(router.__file__).resolve().parent


def _bash_event(command: str) -> dict:
    return {"session_id": "sib", "tool_name": "Bash", "tool_input": {"command": command}}


class TestCanonicalIdentity:
    def test_module_has_one_canonical_package_identity(self) -> None:
        assert sys.modules["hooks.scripts.direct_command_guard"] is dcg


class TestRegistration:
    def test_the_router_runs_it_on_every_pretooluse_call(self) -> None:
        assert dcg.handle_block_direct_commands in router._HANDLERS["PreToolUse"]

    def test_the_deny_writer_has_one_definition(self) -> None:
        """This gate refuses through the shared ``emit_pretooluse_deny``, not a writer of its own."""
        assert dcg.emit_pretooluse_deny is pretooluse_deny.emit_pretooluse_deny
        assert pretooluse_deny.emit_pretooluse_deny.__module__ == "hooks.scripts.pretooluse_deny"

    def test_the_handler_denies_a_real_bypass(self, capsys: pytest.CaptureFixture[str]) -> None:
        """Non-vacuous: the handler denies a bypass of the t3 CLI."""
        assert dcg.handle_block_direct_commands(_bash_event("python manage.py runserver")) is True
        deny = json.loads(capsys.readouterr().out.strip())
        assert deny["permissionDecision"] == "deny"

    def test_patching_a_helper_reaches_the_handler(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Patching the denylist matcher affects the handler the router drives — one module object."""
        monkeypatch.setattr(dcg, "deny_match", lambda _command: None)
        assert dcg.handle_block_direct_commands(_bash_event("python manage.py runserver")) is not True


class TestColdImport:
    def test_imports_with_stdlib_only_no_django(self) -> None:
        """A fresh interpreter imports the sibling with one stdlib-only module of teatree and no Django."""
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    "import sys; sys.path.insert(0, sys.argv[1]); "
                    "import direct_command_guard as s; "
                    "assert 'django' not in sys.modules, 'django imported at module top'; "
                    "loaded = {m for m in sys.modules if m.partition('.')[0] == 'teatree'}; "
                    "assert loaded == {'teatree', 'teatree.hooks', 'teatree.hooks.git_bypass_detect'}, loaded; "
                    "print(s.handle_block_direct_commands({'tool_name': 'Edit', 'tool_input': {}}))"
                ),
                str(_SCRIPTS_DIR),
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
            env={"PATH": "/usr/bin:/bin"},
        )
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "False"


def test_the_bypass_patterns_have_one_home() -> None:
    shared = {*git_bypass_detect.VALUE_BYPASSES, *git_bypass_detect.REDIRECT_BYPASSES, *git_bypass_detect.FLAG_BYPASSES}
    own = "".join(pattern.pattern for pattern, _reason in {*dcg.BLOCKED_COMMANDS} - shared)

    assert shared <= {*dcg.BLOCKED_COMMANDS}
    assert not [word for word in ("hooksPath", "no-verify", "no-gpg-sign", "SKIP=", "refs/remotes") if word in own]


class TestAReadingLeaderAllowsItsOwnSegmentOnly:
    @pytest.mark.parametrize(
        "command",
        [
            "echo ok\npip install example",
            "echo ok & pip install example",
            "cat notes.txt\ngit commit --no-verify -m x",
            "catalogue; pip install example",
        ],
    )
    def test_a_command_started_after_it_is_still_read(self, command: str) -> None:
        assert dcg.deny_match(command) is not None

    @pytest.mark.parametrize(
        "command",
        [
            "grep -rn 'pip install' docs 2>&1",
            "echo 'pip install example' &> notes.txt",
            "t3 teatree ticket comment 7 --body 'first line\npip install example'",
            "cat docs/install.md",
        ],
    )
    def test_a_name_it_only_reads_is_allowed(self, command: str) -> None:
        assert dcg.deny_match(command) is None

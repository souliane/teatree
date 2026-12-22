"""PreToolUse gate test: deny a raw, guessed-pid ``kill``.

The handler ``handle_block_raw_pid_kill`` routes a Bash ``kill <pid>`` /
``kill -9 <pid>`` through the safe-kill helper guidance instead of letting the
agent signal a process it identified by 'looks idle'. ``pkill``/``killall`` and
``%job``/``$VAR`` targets pass through.
"""

import json
from pathlib import Path

import pytest

from hooks.scripts import raw_pid_kill_guard, state_files
from hooks.scripts.raw_pid_kill_guard import handle_block_raw_pid_kill


@pytest.fixture(autouse=True)
def _isolate_state_dir(tmp_path: Path):
    original = state_files.STATE_DIR
    state_files.STATE_DIR = tmp_path / "state"
    state_files.STATE_DIR.mkdir(parents=True, exist_ok=True)
    yield
    state_files.STATE_DIR = original


def _bash_event(command: str, tool_name: str = "Bash") -> dict:
    return {
        "session_id": "sess-kill",
        "tool_name": tool_name,
        "tool_input": {"command": command},
    }


def _parse_deny(capsys: pytest.CaptureFixture[str]) -> dict | None:
    output = capsys.readouterr().out.strip()
    if not output:
        return None
    return json.loads(output)


class TestDeniesRawPidKill:
    @pytest.mark.parametrize(
        "command",
        ["kill 4242", "kill -9 4242", "kill -SIGKILL 4242", "kill -s TERM 4242"],
    )
    def test_raw_pid_kill_is_denied(self, command: str, capsys: pytest.CaptureFixture[str]) -> None:
        assert handle_block_raw_pid_kill(_bash_event(command)) is True
        payload = _parse_deny(capsys)
        assert payload is not None
        assert payload["permissionDecision"] == "deny"
        assert "t3 <overlay> safe-kill" in payload["permissionDecisionReason"]


class TestAllowsSafeCommands:
    @pytest.mark.parametrize(
        "command",
        [
            "kill -0 4242",
            "pkill -9 chrome",
            "killall node",
            "kill %1",
            "kill $PID",
            "kill -9 $(pgrep claude)",
            "ps -axo pid,comm",
        ],
    )
    def test_non_raw_pid_kill_passes(self, command: str, capsys: pytest.CaptureFixture[str]) -> None:
        assert handle_block_raw_pid_kill(_bash_event(command)) is False
        assert _parse_deny(capsys) is None

    def test_non_bash_tool_passes(self, capsys: pytest.CaptureFixture[str]) -> None:
        assert handle_block_raw_pid_kill(_bash_event("kill 4242", tool_name="Edit")) is False
        assert _parse_deny(capsys) is None


class TestTheGateHasItsOwnSwitch:
    def _switch(self, monkeypatch: pytest.MonkeyPatch, *, enabled: bool) -> None:
        monkeypatch.setattr(raw_pid_kill_guard, "teatree_bool_setting", lambda key: enabled if key == _SWITCH else True)

    def test_switched_off_it_lets_the_kill_through(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        self._switch(monkeypatch, enabled=False)

        assert handle_block_raw_pid_kill(_bash_event("kill 4242")) is False
        assert _parse_deny(capsys) is None

    def test_switched_on_it_denies(self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
        self._switch(monkeypatch, enabled=True)

        assert handle_block_raw_pid_kill(_bash_event("kill 4242")) is True
        assert _parse_deny(capsys) is not None


_SWITCH = "raw_pid_kill_gate_enabled"

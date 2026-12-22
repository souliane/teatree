"""Credential-gate liveness through the real router subprocess.

A credential shape is blocked on every surface regardless of destination, private
repositories included. The proof runs end-to-end through the REAL router subprocess (the
live hook's ``python3 hook_router.py --event PreToolUse`` invocation), so it is
deterministic without a visibility probe and covers the whole subprocess deny path.
"""

import json
import subprocess
import sys
from pathlib import Path

import pytest

_HOOK_ROUTER = Path(__file__).resolve().parents[2] / "hooks" / "scripts" / "hook_router.py"

# The classic AWS example access key — a well-known FAKE credential that matches
# the ``AKIA[A-Z0-9]{16}`` secret pattern without being a real secret.
_FAKE_SECRET = "AKIAIOSFODNN7EXAMPLE"


def _private_post_with(payload: str) -> str:
    return f'gh issue create --repo acme-corp/platform/service --title t --body "{payload}"'


def _bash(command: str) -> dict[str, object]:
    return {"tool_name": "Bash", "tool_input": {"command": command}}


class TestSecretBlockedEndToEndSubprocess:
    """The secret deny fires end-to-end through the real router subprocess (exit 2)."""

    @pytest.fixture
    def hook_env(self, tmp_path: Path) -> dict[str, str]:
        return {
            "PATH": "/usr/bin:/bin:/usr/local/bin",
            "CLAUDE_CODE_ENTRYPOINT": "sdk-py",
            "T3_DATA_DIR": str(tmp_path / "data"),
            "FACTORY_CLAUDE_STATUSLINE_STATE_DIR": str(tmp_path / "state"),
        }

    def _run(self, command: str, env: dict[str, str]) -> tuple[int, str]:
        proc = subprocess.run(
            [sys.executable, str(_HOOK_ROUTER), "--event", "PreToolUse"],
            input=json.dumps(_bash(command)),
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        return proc.returncode, proc.stdout

    def test_secret_pattern_is_blocked_on_a_private_post(self, hook_env: dict[str, str]) -> None:
        rc, out = self._run(_private_post_with(f"deploy key {_FAKE_SECRET} now"), hook_env)
        assert rc == 2, "a secret pattern must deny (exit 2) on a private post too"
        decision = json.loads(out)
        assert decision["permissionDecision"] == "deny"
        assert "secret" in decision["permissionDecisionReason"].lower()

    def test_a_private_post_naming_the_company_is_not_blocked(self, hook_env: dict[str, str]) -> None:
        rc, out = self._run(_private_post_with("acme overlay notes for the customer rollout"), hook_env)
        assert rc == 0, "a private post is never refused for its words"
        assert out == ""

"""The shared ``_fail_open_or_deny`` router for the OVER-DENY gates (NEVER-LOCKOUT).

The over-deny gates (skill-loading, protect-default-branch, validate-mr
broken-env, block-uncovered-diff, agent-plan-gate, and the PRIVATE-surface
quote/banned downgrade) all route their deny through one helper:

- a self-rescue command (``t3 <overlay> gate <name> disable``, ``db migrate``)
    is ALWAYS allowed — no gate may deny the very commands that rescue a lockout;
- otherwise the gate denies normally.

The helper fails CLOSED to enforcement: if the self-rescue resolution itself
errors, it still denies — a broken import must never silently relax a gate.
"""

import json
from io import StringIO
from unittest.mock import patch

import pytest

from hooks.scripts import pretooluse_deny


def _capture(data: dict, reason: str) -> tuple[bool, dict | None]:
    """Invoke the helper, capturing any deny JSON it writes to stdout."""
    buf = StringIO()
    with patch("sys.stdout", buf):
        blocked = pretooluse_deny.fail_open_or_deny(data, reason)
    raw = buf.getvalue().strip()
    payload = json.loads(raw) if raw else None
    return blocked, payload


def _bash(command: str) -> dict:
    return {"tool_name": "Bash", "tool_input": {"command": command}}


class TestDeniesByDefault:
    def test_denies_when_not_self_rescue(self) -> None:
        blocked, payload = _capture(_bash("git push origin main"), "BLOCKED: nope")
        assert blocked is True
        assert payload is not None
        assert payload["permissionDecision"] == "deny"
        assert "BLOCKED: nope" in payload["permissionDecisionReason"]

    def test_denies_for_a_non_bash_tool_call(self) -> None:
        blocked, payload = _capture({"tool_name": "Edit", "tool_input": {"file_path": "/x"}}, "BLOCKED: edit")
        assert blocked is True
        assert payload is not None
        assert payload["permissionDecision"] == "deny"


class TestSelfRescueAlwaysAllowed:
    @pytest.mark.parametrize(
        "command",
        [
            "t3 acme gate skill-loading disable",
            "t3 acme gate skill-loading disable",
            "t3 acme db migrate",
            "python manage.py migrate",
        ],
    )
    def test_self_rescue_command_is_never_denied(self, command: str) -> None:
        blocked, payload = _capture(_bash(command), "BLOCKED: nope")
        assert blocked is False, f"self-rescue command must never be denied: {command!r}"
        assert payload is None


class TestFailsClosedOnResolutionError:
    """A crash in the self-rescue resolution still DENIES.

    The helper must never let a broken import or a raising resolver silently
    relax the gate — uncertainty errs toward enforcement here (the opposite
    of the gates' own broken-env posture, because this helper IS the relax
    path and must not relax by accident).
    """

    def test_resolver_exception_still_denies(self) -> None:
        def _boom(_command: str) -> bool:
            msg = "resolver blew up"
            raise RuntimeError(msg)

        with patch.object(pretooluse_deny, "_is_self_rescue", _boom):
            blocked, payload = _capture(_bash("git push origin main"), "BLOCKED: nope")
        assert blocked is True
        assert payload is not None
        assert payload["permissionDecision"] == "deny"

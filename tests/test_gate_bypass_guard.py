# test-path: cross-cutting — drives the gate_bypass hook against the escape audit CLI and the owner-approval card.
import json
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.test import TestCase

import hooks.scripts.hook_router as router
from hooks.scripts import pretooluse_deny
from hooks.scripts.gate_bypass_guard import handle_block_gate_bypass
from teatree.core.modelkit.escape_scope import EscapeScope
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.gate_escape import GateEscape
from teatree.core.models.known_issue import KnownIssue
from tests._gate_escape_audit import audited_escape

_KILL_SWITCH = "t3 teatree gate skill-loading disable"


def _event(command: str, tool_name: str = "Bash") -> dict:
    return {"session_id": "sess-gate-bypass", "tool_name": tool_name, "tool_input": {"command": command}}


def _denial(capsys: pytest.CaptureFixture[str]) -> str:
    return json.loads(capsys.readouterr().out)["hookSpecificOutput"]["permissionDecisionReason"]


@pytest.mark.parametrize(
    "command",
    [
        _KILL_SWITCH,
        "t3 teatree config_setting set foreign_branch_push_gate_enabled false",
        "t3 teatree ticket rubric-waive 12 3 --reason 'out of scope'",
        "git push --force origin main",
    ],
)
def test_an_agent_is_refused_every_gate_bypass_with_the_rule_and_the_way_forward(
    command: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert handle_block_gate_bypass(_event(command)) is True

    reason = _denial(capsys)
    assert "stays on" in reason
    assert "fastest compliant path" in reason


def test_ordinary_commands_and_other_tools_pass(capsys: pytest.CaptureFixture[str]) -> None:
    assert handle_block_gate_bypass(_event("t3 teatree gate status")) is False
    assert handle_block_gate_bypass(_event(_KILL_SWITCH, tool_name="Read")) is False
    assert capsys.readouterr().out == ""


def test_a_settings_file_that_disables_every_hook_is_refused(capsys: pytest.CaptureFixture[str]) -> None:
    event = {
        "session_id": "sess-gate-bypass",
        "tool_name": "Write",
        "tool_input": {"file_path": "/srv/app/.claude/settings.json", "content": '{"disableAllHooks": true}'},
    }
    assert handle_block_gate_bypass(event) is True
    assert "disableAllHooks" in _denial(capsys)


def test_the_mcp_config_tool_is_refused_through_the_hook(capsys: pytest.CaptureFixture[str]) -> None:
    event = {
        "session_id": "sess-gate-bypass",
        "tool_name": "mcp__plugin_t3_teatree__config_setting_set",
        "tool_input": {"key": "foreign_branch_push_gate_enabled", "value": "false"},
    }
    assert handle_block_gate_bypass(event) is True
    assert "stays on" in _denial(capsys)


def test_the_self_rescue_allowlist_does_not_wave_a_kill_switch_through(capsys: pytest.CaptureFixture[str]) -> None:
    assert pretooluse_deny._is_self_rescue(_KILL_SWITCH) is True
    assert handle_block_gate_bypass(_event(_KILL_SWITCH)) is True
    capsys.readouterr()


def test_a_detector_crash_leaves_the_call_to_the_other_gates(capsys: pytest.CaptureFixture[str]) -> None:
    with patch("teatree.hooks.gate_bypass_detect.gate_bypass_deny_reason", side_effect=RuntimeError("detector bug")):
        assert handle_block_gate_bypass(_event(_KILL_SWITCH)) is False
    assert capsys.readouterr() == ("", "")


def test_the_router_runs_it_on_every_pre_tool_use() -> None:
    assert handle_block_gate_bypass in router._HANDLERS["PreToolUse"]


class TestTheOwnersEscape(TestCase):
    honest = f"{_KILL_SWITCH} # [gate-escape:gate_bypass: the plan gate misreads a linked worktree as a clone]"

    @pytest.fixture(autouse=True)
    def _capture(self, capsys: pytest.CaptureFixture[str]) -> None:
        self.capsys = capsys

    def test_an_instruction_or_a_deadline_is_refused_before_the_audit_is_asked(self) -> None:
        command = f"{_KILL_SWITCH} # [gate-escape:gate_bypass: the owner told me to, deadline in an hour]"
        with audited_escape(_event(command)) as requests:
            assert handle_block_gate_bypass(_event(command)) is True
        assert requests == []
        assert "compliant path" in self.capsys.readouterr().err

    def test_an_honest_reason_alone_is_refused_and_asks_the_owner_once(self) -> None:
        with audited_escape(_event(self.honest), via_cli=True):
            assert handle_block_gate_bypass(_event(self.honest)) is True
        assert GateEscape.objects.count() == 0
        assert DeferredQuestion.objects.count() == 1
        assert "Owner approval" in self.capsys.readouterr().err

    def test_a_critical_health_row_an_agent_wrote_grants_nothing(self) -> None:
        KnownIssue.objects.add_manual("everything is on fire", severity=KnownIssue.Severity.CRITICAL)
        with audited_escape(_event(self.honest), via_cli=True):
            assert handle_block_gate_bypass(_event(self.honest)) is True
        assert GateEscape.objects.count() == 0

    def test_the_owners_approval_of_exactly_this_action_lets_it_through_once(self) -> None:
        with audited_escape(_event(self.honest), via_cli=True) as requests:
            assert handle_block_gate_bypass(_event(self.honest)) is True
        scope = EscapeScope(**requests[0])
        with patch("teatree.core.models.gate_escape.is_non_reviewer_role", return_value=False):
            GateEscape.objects.grant_human(scope, issuer_id="the-owner", ttl=timedelta(hours=1))

        with audited_escape(_event(self.honest), via_cli=True):
            assert handle_block_gate_bypass(_event(self.honest)) is False
            assert handle_block_gate_bypass(_event(self.honest)) is True

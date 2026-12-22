from pathlib import Path

import pytest
import yaml

from teatree.hooks.gate_bypass_detect import (
    gate_bypass_deny_reason,
    mcp_write_deny_reason,
    owner_setting_key,
    settings_write_deny_reason,
)
from teatree.mcp.write_tools import refuse_reason

_CORPUS = yaml.safe_load((Path(__file__).parent / "gate_bypass_refusals.yaml").read_text(encoding="utf-8"))
REFUSED = [(row["id"], row["command"]) for row in _CORPUS["refuse"]]
ALLOWED = _CORPUS["allow"]


@pytest.mark.parametrize(("label", "command"), REFUSED, ids=[row[0] for row in REFUSED])
def test_a_gate_bypass_is_refused_with_the_rule_and_the_compliant_path(label: str, command: str) -> None:
    reason = gate_bypass_deny_reason(command)
    assert reason is not None, label
    assert reason.startswith("BLOCKED:")
    assert "stays on" in reason
    assert "fastest compliant path" in reason


@pytest.mark.parametrize("command", ALLOWED)
def test_ordinary_work_and_re_enabling_a_gate_pass(command: str) -> None:
    assert gate_bypass_deny_reason(command) is None


def test_a_settings_file_that_disables_every_hook_is_refused() -> None:
    reason = settings_write_deny_reason("/srv/app/.claude/settings.json", '{"disableAllHooks": true}')
    assert reason is not None
    assert "disableAllHooks" in reason


@pytest.mark.parametrize(
    ("path", "text"),
    [
        ("/srv/app/.claude/settings.json", '{"disableAllHooks": false}'),
        ("/srv/app/.claude/settings.json", '{"permissions": {}}'),
        ("/srv/repo/docs/notes.md", "set disableAllHooks: true to test"),
    ],
)
def test_other_settings_writes_pass(path: str, text: str) -> None:
    assert settings_write_deny_reason(path, text) is None


_MCP_TOOL = "mcp__plugin_t3_teatree__config_setting_set"


@pytest.mark.parametrize(
    "tool_input",
    [
        {"key": "foreign_branch_push_gate_enabled", "value": "false"},
        {"key": "foreign_branch_push_gate_enabled", "value": False},
        {"key": "renovate_author_logins", "value": '["someone"]'},
    ],
)
def test_the_mcp_config_tool_is_refused_for_the_same_writes_as_the_cli(tool_input: dict[str, object]) -> None:
    reason = mcp_write_deny_reason(_MCP_TOOL, tool_input)
    assert reason is not None
    assert reason.startswith("BLOCKED:")


@pytest.mark.parametrize(
    ("tool", "tool_input"),
    [
        (_MCP_TOOL, {"key": "foreign_branch_push_gate_enabled", "value": "true"}),
        (_MCP_TOOL, {"key": "provision_max_concurrency", "value": "4"}),
        ("mcp__plugin_t3_teatree__ticket_get", {"key": "foreign_branch_push_gate_enabled", "value": "false"}),
    ],
)
def test_other_mcp_calls_and_re_enabling_pass(tool: str, tool_input: dict[str, object]) -> None:
    assert mcp_write_deny_reason(tool, tool_input) is None


def test_the_mcp_server_itself_refuses_the_owner_only_keys_the_hook_names() -> None:
    assert refuse_reason("foreign_branch_push_gate_enabled")
    assert not refuse_reason("provision_max_concurrency")


@pytest.mark.parametrize(
    ("path", "text"),
    [
        ("/srv/app/.claude/settings.local.json", '{"disableAllHooks": true}'),
        ("/srv/app/.claude/settings.json", '{"disableAllHooks":true}'),
    ],
)
def test_an_edit_that_turns_the_hooks_off_is_refused(path: str, text: str) -> None:
    assert settings_write_deny_reason(path, text) is not None


@pytest.mark.parametrize(
    ("path", "text"),
    [
        ("/srv/app/.teatree.toml", "foreign_branch_push_gate_enabled = true"),
        ("/srv/app/.teatree.toml", "foreign_branch_push_gate_enabled = false"),
        ("/srv/app/teatree/src/teatree/config/defaults.toml", "foreign_branch_push_gate_enabled = false"),
        ("/srv/app/pyproject.toml", "foreign_branch_push_gate_enabled = false"),
    ],
)
def test_a_toml_edit_passes_because_the_gate_keys_are_read_from_the_store(path: str, text: str) -> None:
    assert settings_write_deny_reason(path, text) is None


@pytest.mark.parametrize(
    ("tool", "arguments", "expected"),
    [
        (_MCP_TOOL, {"key": "foreign_branch_push_gate_enabled", "value": False}, "foreign_branch_push_gate_enabled"),
        (_MCP_TOOL, {"key": "foreign_branch_push_gate_enabled", "value": True}, ""),
        (
            "Bash",
            {"command": "t3 teatree config_setting set foreign_branch_push_gate_enabled false"},
            "foreign_branch_push_gate_enabled",
        ),
        ("Bash", {"command": "t3 teatree config_setting set provision_max_concurrency 2"}, ""),
        ("Read", {"command": "t3 teatree config_setting set foreign_branch_push_gate_enabled false"}, ""),
    ],
)
def test_only_a_refused_setting_write_is_attributed_to_the_owner(
    tool: str, arguments: dict[str, object], expected: str
) -> None:
    assert owner_setting_key(tool, arguments) == expected

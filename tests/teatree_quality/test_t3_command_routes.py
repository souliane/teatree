"""`t3` is optional: a plugin-loaded skill names the MCP tool for every command one serves, and no other command."""

import re
from pathlib import Path

from teatree.mcp.write_tools import TOOL_SEAMS
from teatree.quality.skill_cli_ratchet import build_report, load_config
from teatree.quality.t3_command_routes import T3_CLI_ONLY, T3_MCP_COVERED, CliOnly, cli_only_reason, command_words

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SEAM_COMMAND = re.compile(r"call_command\('([\w-]+)', '([\w-]+)'")
# Lines in files the remote-MCP branch rewrites; they leave this list when that branch lands.
_AWAITING_THE_REMOTE_MCP_BRANCH = frozenset(
    {
        "skills/setup/SKILL.md::t3 config_setting set",
    }
)


def test_every_command_an_mcp_write_tool_runs_routes_to_that_tool() -> None:
    routed = {
        f"{group} {verb}": tool
        for tool, seam in TOOL_SEAMS.items()
        if (match := _SEAM_COMMAND.search(seam)) is not None
        for group, verb in [match.groups()]
    }

    assert routed
    assert {pair: T3_MCP_COVERED.get(pair) for pair in routed} == routed


def test_no_plugin_loaded_skill_requires_t3() -> None:
    report = build_report(root=_REPO_ROOT, config=load_config(_REPO_ROOT / "pyproject.toml"))

    required = {key for key in report.live_keys if "::t3 " in key}

    assert required <= _AWAITING_THE_REMOTE_MCP_BRANCH, sorted(required - _AWAITING_THE_REMOTE_MCP_BRANCH)


def test_a_verb_key_overrides_its_group() -> None:
    assert cli_only_reason(command_words(" <overlay> review approve-on-behalf acme/w!7")) is CliOnly.CONSENT
    assert cli_only_reason(command_words(" teatree review run 7")) is CliOnly.FACTORY_HOST
    assert cli_only_reason(command_words(" frobnicate now")) is None


def test_no_command_is_both_served_and_kept() -> None:
    assert set(T3_MCP_COVERED).isdisjoint(T3_CLI_ONLY)


def test_a_card_verb_with_no_tool_yet_is_named_an_open_gap() -> None:
    assert cli_only_reason(command_words(" <overlay> questions coordinate 7 x --basis 3")) is CliOnly.TOOL_GAP
    assert cli_only_reason(command_words(" <overlay> live steer 7 --text x")) is CliOnly.TOOL_GAP

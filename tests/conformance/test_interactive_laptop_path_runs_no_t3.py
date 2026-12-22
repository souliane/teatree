"""The interactive skill keeps laptop commands separate from factory-host commands."""

import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
INTERACTIVE = ROOT / "skills" / "interactive"
LAPTOP_PATH = (INTERACTIVE / "SKILL.md", INTERACTIVE / "references" / "attended-session-rules.md")
FACTORY_HOST = INTERACTIVE / "references" / "factory-host-session.md"
T3_COMMAND = re.compile(r"`t3 [a-z<]|^t3 [a-z<]", re.MULTILINE)
KEPT_COMMANDS = (
    "questions dismiss",
    "questions apply-recorded",
    "questions answer-as-owner",
    "directive capture",
    "ticket plan",
    "loop directives show",
    "live steer",
    "mcp serve --interactive",
    "agent --phase coding",
)


def _t3_commands(text: str) -> list[str]:
    return T3_COMMAND.findall(text)


@pytest.mark.parametrize("path", LAPTOP_PATH, ids=lambda path: path.name)
def test_the_laptop_path_names_no_t3_command(path: Path) -> None:
    assert _t3_commands(path.read_text(encoding="utf-8")) == []


@pytest.mark.parametrize(
    "planted",
    ["Run `t3 directive capture x`.", "```bash\nt3 loop status\n```", "Run `t3 <overlay> ticket plan 1`."],
)
def test_the_scan_finds_a_t3_command_in_prose_and_in_a_code_block(planted: str) -> None:
    assert _t3_commands(planted)


@pytest.mark.parametrize("prose", ["a live t3 worktree", "`t3 …` reads", "t3:review", "`t3`"])
def test_the_scan_leaves_prose_that_is_not_a_command(prose: str) -> None:
    assert _t3_commands(prose) == []


def test_every_command_the_laptop_path_dropped_is_kept_for_the_factory_host() -> None:
    kept = FACTORY_HOST.read_text(encoding="utf-8")

    assert [command for command in KEPT_COMMANDS if command not in kept] == []


def test_the_laptop_section_sends_the_factory_host_steps_to_the_reference_and_installs_a_script_that_ships() -> None:
    skill = (INTERACTIVE / "SKILL.md").read_text(encoding="utf-8")

    assert "references/factory-host-session.md" in skill
    assert "${CLAUDE_SKILL_DIR}/../../hooks/scripts/statusline_setup.sh" in skill
    assert (ROOT / "hooks" / "scripts" / "statusline_setup.sh").is_file()
    assert (ROOT / "hooks" / "scripts" / "statusline.sh").is_file()


def test_the_plugin_and_interactive_skill_share_one_capture_disclosure() -> None:
    page = (ROOT / "docs" / "plugins.md").read_text(encoding="utf-8")
    skill = (INTERACTIVE / "SKILL.md").read_text(encoding="utf-8")
    disclosures = [line for line in skill.splitlines() if line.startswith("Request tracking keeps ")]

    assert len(disclosures) == 1
    [disclosure] = disclosures
    assert (
        f"<!-- BEGIN GENERATED: request-capture-disclosure -->\n{disclosure}\n"
        "<!-- END GENERATED: request-capture-disclosure -->"
    ) in page
    assert "<!-- BEGIN GENERATED: request-capture-disclosure -->" not in skill


def test_the_disclosure_says_what_is_kept_and_who_can_read_it() -> None:
    skill = (INTERACTIVE / "SKILL.md").read_text(encoding="utf-8")
    [disclosure] = [line for line in skill.splitlines() if line.startswith("Request tracking keeps ")]

    assert all(
        phrase in disclosure
        for phrase in (
            "harness to-do list",
            "captures no prompt",
            "own paraphrase",
            "fingerprints of the chat messages admins send",
            "factory admins can read",
        )
    )


def test_the_installed_hooks_do_not_capture_or_export_session_prompts() -> None:
    manifest = json.loads((ROOT / "hooks" / "factory-hooks.json").read_text(encoding="utf-8"))
    commands = [
        hook["command"]
        for entries in manifest["hooks"].values()
        for entry in entries
        for hook in entry["hooks"]
        if hook["type"] == "command"
    ]

    assert not [command for command in commands if "/scripts/hooks/owner_ask_" in command]


def test_laptop_filing_checks_the_authenticated_tools_reply() -> None:
    skill = (INTERACTIVE / "SKILL.md").read_text(encoding="utf-8")
    tracking = skill.split("## Tracking requests", 1)[1].split("\n## ", 1)[0]

    assert "owner_ask_status" in tracking
    assert "owner_ask_file" in tracking
    assert "ask_id" in tracking
    assert "refuses" in tracking


def test_checking_leaves_selection_to_the_attended_sessions_rule() -> None:
    checking = (ROOT / "skills" / "checking" / "SKILL.md").read_text(encoding="utf-8")
    reconcile = checking.split("### Harness-TODO maintenance", 1)[1]

    assert "the attended session's Tracking requests rule" in reconcile
    assert "<forgotten ask>" not in reconcile

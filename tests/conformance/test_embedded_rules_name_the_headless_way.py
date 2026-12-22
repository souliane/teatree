"""The rules every run embeds never send a headless run to a tool its grant denies without naming its own way."""

import re
from pathlib import Path

from teatree.agents._runner_options import _EXTERNAL_CONTACT_BUILTINS

RULES = Path(__file__).resolve().parents[2] / "skills" / "rules" / "SKILL.md"
#: How a line tells a headless run its own way: it returns needs_user_input, or uses the tool only where it has it.
HEADLESS_WAYS = ("needs_user_input", "where your tool list has it")
_DENIED = re.compile(r"\b(" + "|".join(_EXTERNAL_CONTACT_BUILTINS) + r")\b")


def _lines_sending_a_headless_run_to_a_denied_tool(text: str) -> list[str]:
    return [
        line
        for line in text.splitlines()
        if _DENIED.search(line) and (line.startswith("#") or not any(way in line for way in HEADLESS_WAYS))
    ]


def test_every_denied_tool_the_embedded_rules_name_comes_with_the_headless_way() -> None:
    assert _lines_sending_a_headless_run_to_a_denied_tool(RULES.read_text(encoding="utf-8")) == []


def test_the_rule_sees_a_heading_and_a_line_that_name_a_denied_tool_alone() -> None:
    text = "## Always Use AskUserQuestion\nAsk once via AskUserQuestion.\nWatch with a Monitor where your tool list has it.\n"

    assert _lines_sending_a_headless_run_to_a_denied_tool(text) == [
        "## Always Use AskUserQuestion",
        "Ask once via AskUserQuestion.",
    ]

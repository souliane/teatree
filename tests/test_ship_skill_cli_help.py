"""The shipping workflow directs agents to command help for option definitions."""

import re
from pathlib import Path

_SKILL = Path(__file__).resolve().parents[1] / "skills/ship/SKILL.md"


def test_shipping_option_references_resolve_to_live_help() -> None:
    text = _SKILL.read_text(encoding="utf-8")
    commands = {"t3 push --help", "t3 <overlay> pr create --help"}
    assert commands <= set(re.findall(r"`([^`\n]+ --help)`", text))
    assert not re.findall(r"^\s*[-*]\s+`--[\w-]+`", text, re.MULTILINE), "Describe options in command help"

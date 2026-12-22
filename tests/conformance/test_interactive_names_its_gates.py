"""The interactive skill states the attended session's contract; points without a hook name their rule."""

import re
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]
_SKILL = (_ROOT / "skills" / "interactive" / "SKILL.md").read_text(encoding="utf-8")
_CONTRACT = re.search(r"^## The attended session's contract\n(.*?)(?=^## )", _SKILL, re.DOTALL | re.MULTILINE)


def test_the_skill_states_the_direction_and_seven_numbered_points() -> None:
    assert _CONTRACT is not None, "skills/interactive/SKILL.md lost its contract section"
    section = _CONTRACT.group(1)

    assert "needed less and less" in section
    assert re.findall(r"^(\d)\. \*\*", section, re.MULTILINE) == ["1", "2", "3", "4", "5", "6", "7"]


@pytest.mark.parametrize("reference", ["Tickets", "Memory and promotion"])
def test_the_two_points_without_a_hook_point_at_the_rules_that_hold_them(reference: str) -> None:
    rules = (_ROOT / "skills" / "interactive" / "references" / "attended-session-rules.md").read_text(encoding="utf-8")

    assert _CONTRACT is not None
    assert "references/attended-session-rules.md" in _CONTRACT.group(1)
    assert f"\n## {reference}\n" in rules

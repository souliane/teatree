"""The rule that a maintained text states the current state is written once and the other skills point to it."""

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
HOME = "skills/rules/references/reporting.md"
SECTION = "A Maintained Text States the Current State"
POINTERS = ("skills/e2e/SKILL.md", "skills/sweeping-tickets/SKILL.md")
_RESTATEMENT = re.compile(r"(?i)no \"previously\"|current state only|never a growing log|no \"used to\"")


def restating(texts: dict[str, str]) -> list[str]:
    return sorted(path for path, text in texts.items() if path != HOME and _RESTATEMENT.search(text))


def _skill_texts() -> dict[str, str]:
    paths = [*REPO.glob("skills/**/*.md"), *REPO.glob("agents/*.md")]
    return {path.relative_to(REPO).as_posix(): path.read_text(encoding="utf-8") for path in paths}


def test_the_rule_has_one_home_and_the_other_skills_point_to_it() -> None:
    texts = _skill_texts()

    assert f"## {SECTION}" in texts[HOME]
    assert _RESTATEMENT.search(texts[HOME])
    assert [path for path in POINTERS if f'§ "{SECTION}"' not in texts[path]] == []
    assert restating(texts) == []


def test_a_second_statement_of_the_rule_is_seen() -> None:
    planted = {
        HOME: 'A document states the current rule, with no "previously" note.',
        "skills/x/SKILL.md": "**A plan describes the CURRENT state only.**",
    }

    assert restating(planted) == ["skills/x/SKILL.md"]

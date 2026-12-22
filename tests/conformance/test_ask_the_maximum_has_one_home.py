"""Doing the maximum before asking anyone is written once; every surface that asks a person links it or obeys it."""

import pytest

from tests.conformance._one_home import files_carrying, flat
from tests.conformance._src_tree import REPO_ROOT

HOME = "skills/rules/references/asking-questions.md"
SECTION = "Do the Maximum Before Asking Anyone"
LINK = f'`{HOME}` § "{SECTION}"'

#: Sentences only the home may carry; a second copy anywhere else is a defect.
HOME_WORDING = (
    "do first what your own access allows",
    "never a list of choices",
    'never "do not merge yet"',
    "send it only when everything in it is done",
    "ask only for what no change of ours can do",
)

ROUTED_SKILLS = (
    "skills/coordinating/SKILL.md",
    "skills/interactive/SKILL.md",
    "skills/escalation-composer/SKILL.md",
    "skills/review-request/SKILL.md",
)


def test_the_home_carries_the_section_and_rule_three_links_it() -> None:
    home = (REPO_ROOT / HOME).read_text(encoding="utf-8")
    assert f"## {SECTION}" in home
    assert all(sentence in flat(home) for sentence in HOME_WORDING)
    rule_three = next(
        line
        for line in (REPO_ROOT / "skills" / "rules" / "RULES.md").read_text(encoding="utf-8").splitlines()
        if line.startswith("3. ")
    )
    assert LINK in rule_three


def test_the_wording_has_one_home() -> None:
    assert files_carrying(HOME_WORDING) == {HOME}


@pytest.mark.parametrize("skill", ROUTED_SKILLS)
def test_each_asking_skill_links_the_home_instead_of_restating_it(skill: str) -> None:
    text = (REPO_ROOT / skill).read_text(encoding="utf-8")
    assert LINK in text
    assert not any(sentence in flat(text) for sentence in HOME_WORDING)

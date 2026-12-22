"""A card offers splitting a fix round only as the answer to size, from `fix_round_decision.smaller_steps_option`.

When a fix round ends without a new commit the cause is found first; splitting is right only when the cause is that
the findings are too large for one round, so no card builds the split anywhere else.
"""

import ast

from teatree.core.modelkit.fix_round_decision import SMALLER_STEPS, SPLIT_ONLY_FOR_SIZE, smaller_steps_option
from tests.conformance._src_tree import REPO_ROOT, every_src_module

HOME = "teatree/core/modelkit/fix_round_decision.py"
COORDINATING_SKILL = REPO_ROOT / "skills" / "coordinating" / "SKILL.md"


def _called(node: ast.AST) -> str:
    if not isinstance(node, ast.Call):
        return ""
    return getattr(node.func, "id", getattr(node.func, "attr", ""))


def _builds_the_split(node: ast.AST) -> bool:
    return _called(node) == "CardOption" and any(
        isinstance(arg, ast.Name) and arg.id == "SMALLER_STEPS" for arg in ast.walk(node)
    )


def test_the_split_option_names_size_as_its_only_cause() -> None:
    option = smaller_steps_option("I continue with the smallest finding on its own.")

    assert option.label == SMALLER_STEPS
    assert option.description.startswith(SPLIT_ONLY_FOR_SIZE)
    assert not option.recommended


def test_no_card_builds_the_split_outside_its_home() -> None:
    offenders = {
        path
        for path, tree in every_src_module()
        if path != HOME and any(_builds_the_split(node) for node in ast.walk(tree))
    }

    assert offenders == set()


def test_the_coordinating_skill_answers_a_round_without_a_commit_by_finding_the_cause_first() -> None:
    text = COORDINATING_SKILL.read_text(encoding="utf-8")

    assert "ended without a new commit" in text
    assert "find the cause first" in text.casefold()
    assert SPLIT_ONLY_FOR_SIZE in text

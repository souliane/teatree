"""A finding's necessity and scope answers are spelled in the finding's own module and derived everywhere else."""

import ast

from tests.conformance._src_tree import SRC_DIR, src_modules

HOME = "core/models/finding_standard.py"
ANSWERS = frozenset({"in_change", "outside_change"})


def _spelling_an_answer(trees: dict[str, ast.Module]) -> set[str]:
    return {
        path
        for path, tree in trees.items()
        if any(
            isinstance(node, ast.Constant) and isinstance(node.value, str) and ANSWERS & set(node.value.split())
            for node in ast.walk(tree)
        )
    }


def test_only_the_finding_module_spells_the_scope_answers() -> None:
    trees = {str(path.relative_to(SRC_DIR)): tree for path, tree in src_modules() if "migrations" not in path.parts}

    assert _spelling_an_answer(trees) == {HOME}


def test_a_second_spelling_is_seen() -> None:
    assert _spelling_an_answer({"a.py": ast.parse('ENUM = ["in_change", "outside_change"]')}) == {"a.py"}
    assert _spelling_an_answer({"b.py": ast.parse('TEXT = "a change in scope"')}) == set()

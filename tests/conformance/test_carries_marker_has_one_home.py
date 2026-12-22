"""The line that declares a merge round is spelled where it is parsed and named everywhere else."""

import ast

from tests.conformance._src_tree import SRC_DIR, src_modules

HOME = "core/merge/head_overlap.py"
MARKER = "Carries:"


def _docstrings(tree: ast.Module) -> set[int]:
    owners = (node for node in ast.walk(tree) if isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef))
    return {id(docstring) for owner in owners if (docstring := _docstring_node(owner)) is not None}


def _docstring_node(owner: ast.Module | ast.ClassDef | ast.FunctionDef) -> ast.Constant | None:
    first = owner.body[0] if owner.body else None
    if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str):
        return first.value
    return None


def _spelling_the_marker(trees: dict[str, ast.Module]) -> set[str]:
    return {
        path
        for path, tree in trees.items()
        if any(
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and MARKER in node.value
            and id(node) not in _docstrings(tree)
            for node in ast.walk(tree)
        )
    }


def test_only_the_overlap_module_spells_the_round_marker() -> None:
    trees = {str(path.relative_to(SRC_DIR)): tree for path, tree in src_modules()}

    assert _spelling_the_marker(trees) == {HOME}


def test_a_second_spelling_is_seen_and_a_docstring_is_not() -> None:
    assert _spelling_the_marker({"a.py": ast.parse('LINE = f"Carries: {urls}"')}) == {"a.py"}
    assert _spelling_the_marker({"b.py": ast.parse('"""One ``Carries:`` line declares a round."""')}) == set()

"""The dedupe-marker prefix of a planning question is spelled in one module; every reader imports it."""

import ast

from teatree.core.modelkit.owner_decision import PLANNING_MARKER
from tests.conformance._src_tree import SRC_DIR, src_modules

_HOME = "types.py"


def _spells_the_marker(tree: ast.Module) -> bool:
    return any(isinstance(node, ast.Constant) and node.value == PLANNING_MARKER for node in ast.walk(tree))


def test_the_marker_is_spelled_only_in_its_home() -> None:
    homes = sorted(path.relative_to(SRC_DIR).as_posix() for path, tree in src_modules() if _spells_the_marker(tree))

    assert homes == [_HOME]


def test_a_second_spelling_is_seen() -> None:
    assert _spells_the_marker(ast.parse('MARKER = "planning:"'))
    assert not _spells_the_marker(ast.parse('hint = "use planning:<ticket>:<name>"'))

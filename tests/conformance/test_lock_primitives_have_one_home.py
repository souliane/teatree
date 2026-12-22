"""The control database's lock primitives have one home each: the error classifier and the advisory lock."""

import ast
import re
from collections.abc import Callable
from pathlib import Path

import pytest

from teatree.core.modelkit.db_retry import SERVER_UNAVAILABLE_SQLSTATES, TRANSIENT_LOCK_SQLSTATES
from tests.conformance._src_tree import shipped_modules, walk_nodes

_REPO = Path(__file__).resolve().parents[2]
_SRC = _REPO / "src" / "teatree"
CLASSIFIER_HOME = _SRC / "core" / "modelkit" / "db_retry.py"
ADVISORY_LOCK_HOME = _SRC / "core" / "modelkit" / "advisory_lock.py"
_SQLSTATES = TRANSIENT_LOCK_SQLSTATES | SERVER_UNAVAILABLE_SQLSTATES
_LOCK_WORD = re.compile(r"\blocked\b")


def _sites(home: Path, found: Callable[[ast.AST], bool]) -> set[str]:
    return {
        f"{path.relative_to(_REPO)}:{node.lineno}"
        for path, tree in shipped_modules()
        if path != home
        for node in walk_nodes(tree)
        if found(node)
    }


def test_only_the_classifier_reads_a_sqlstate() -> None:
    def reads_a_sqlstate(node: ast.AST) -> bool:
        match node:
            case ast.Attribute(attr="pgcode"):
                return True
            case ast.Constant(value=str() as value):
                return value in _SQLSTATES
        return False

    assert _sites(CLASSIFIER_HOME, reads_a_sqlstate) == set()


def test_only_the_advisory_lock_home_takes_an_advisory_lock() -> None:
    def takes_an_advisory_lock(node: ast.AST) -> bool:
        return isinstance(node, ast.Constant) and isinstance(node.value, str) and "pg_advisory" in node.value

    assert _sites(ADVISORY_LOCK_HOME, takes_an_advisory_lock) == set()


def matches_lock_text(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Compare)
        and isinstance(node.left, ast.Constant)
        and isinstance(node.left.value, str)
        and bool(_LOCK_WORD.search(node.left.value))
        and any(isinstance(op, ast.In | ast.NotIn) for op in node.ops)
    )


def test_no_module_matches_a_lock_failure_by_its_message() -> None:
    assert _sites(CLASSIFIER_HOME, matches_lock_text) == set()


@pytest.mark.parametrize(
    ("source", "matched"),
    [
        ('"database is locked" in str(error)', True),
        ('"locked" not in message', True),
        ('"blocked" in label.casefold()', False),
    ],
)
def test_a_lock_message_is_matched_as_a_word(source: str, *, matched: bool) -> None:
    assert matches_lock_text(ast.parse(source, mode="eval").body) is matched

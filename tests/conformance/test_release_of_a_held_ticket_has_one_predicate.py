"""Every release of a held ticket reads one predicate, ``admin_answer.affirmative``, over one option reader."""

import ast
from pathlib import Path

from tests.conformance._src_tree import relative_modules, walk_nodes

SRC = Path(__file__).resolve().parents[2] / "src"
HOME = "teatree/started_tickets/admin_answer.py"
RELEASE_SITES = frozenset(f"teatree/started_tickets/{name}.py" for name in ("parks", "waits", "sweep"))
_PREDICATE = "affirmative"
_OPTION_READER = "chosen_option"


def _defining(trees: dict[str, ast.Module], function: str = _PREDICATE) -> set[str]:
    return {
        name
        for name, tree in trees.items()
        for node in walk_nodes(tree)
        if isinstance(node, ast.FunctionDef) and node.name == function
    }


def _calling(trees: dict[str, ast.Module]) -> set[str]:
    return {
        name
        for name, tree in trees.items()
        for node in walk_nodes(tree)
        if isinstance(node, ast.ImportFrom)
        and node.module == "teatree.started_tickets.admin_answer"
        and any(alias.name == _PREDICATE for alias in node.names)
    }


def test_the_predicate_and_its_option_reader_are_defined_once() -> None:
    trees = relative_modules(SRC)

    assert _defining(trees) == {HOME}
    assert _defining(trees, _OPTION_READER) == {HOME}


def test_every_release_site_reads_the_one_predicate() -> None:
    assert _calling(relative_modules(SRC)) >= RELEASE_SITES


def test_the_scan_sees_a_second_definition(tmp_path: Path) -> None:
    (tmp_path / "second.py").write_text("def affirmative(row):\n    return True\n")

    assert _defining(relative_modules(tmp_path)) == {"second.py"}

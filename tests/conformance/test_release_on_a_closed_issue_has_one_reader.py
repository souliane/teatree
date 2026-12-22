"""A wait and a park released by a closed issue read it through one function: ``waits.issue_closed_after``."""

import ast
from pathlib import Path

from tests.conformance._src_tree import relative_modules, walk_nodes

SRC = Path(__file__).resolve().parents[2] / "src"
HOME = "teatree/started_tickets/waits.py"
RELEASE_SITES = frozenset({"teatree/started_tickets/parks.py", HOME})
_READER = "issue_closed_after"
_FORGE_READS = frozenset({"issue_close_verdict", "read_issue", "get_issue"})


def _defining(trees: dict[str, ast.Module]) -> set[str]:
    return {
        name
        for name, tree in trees.items()
        for node in walk_nodes(tree)
        if isinstance(node, ast.FunctionDef) and node.name == _READER
    }


def _called_names(tree: ast.Module) -> set[str]:
    calls = (node.func for node in walk_nodes(tree) if isinstance(node, ast.Call))
    return {func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "") for func in calls}


def test_the_reader_is_defined_once() -> None:
    assert _defining(relative_modules(SRC)) == {HOME}


def test_every_release_site_calls_the_reader_and_the_park_reads_no_issue_itself() -> None:
    trees = relative_modules(SRC)

    assert all(_READER in _called_names(trees[site]) for site in RELEASE_SITES)
    assert not _called_names(trees["teatree/started_tickets/parks.py"]) & _FORGE_READS


def test_the_scan_sees_a_second_definition_and_a_direct_forge_read(tmp_path: Path) -> None:
    (tmp_path / "second.py").write_text("def issue_closed_after(t, u, s):\n    return issue_close_verdict(t, u)\n")

    trees = relative_modules(tmp_path)

    assert _defining(trees) == {"second.py"}
    assert _called_names(trees["second.py"]) & _FORGE_READS == {"issue_close_verdict"}

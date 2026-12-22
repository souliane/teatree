"""The stamps that take a failed task out of the requeue are listed in one place, and one check reads them."""

import ast
from pathlib import Path

from tests.conformance._src_tree import python_files

SRC = Path(__file__).resolve().parents[2] / "src" / "teatree"
HOME = SRC / "core" / "modelkit" / "task_failure_taxonomy.py"
STAMPS = frozenset({"HALT_STAMP", "LIVE_SUCCESSOR_STAMP", "SUPERSEDED_HEAD_STAMP"})


def _names(tree: ast.Module) -> set[str]:
    return {
        node.id if isinstance(node, ast.Name) else node.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Name | ast.Attribute)
    } | {alias.name for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) for alias in node.names}


def _lists_every_stamp(tree: ast.Module) -> bool:
    return _names(tree) >= STAMPS


def test_only_the_taxonomy_names_every_parked_stamp_together() -> None:
    found = [
        str(path.relative_to(SRC))
        for path in python_files(SRC)
        if path != HOME and _lists_every_stamp(ast.parse(path.read_text(encoding="utf-8")))
    ]

    assert found == []


def test_the_scan_sees_a_planted_second_list() -> None:
    planted = ast.parse("from x import HALT_STAMP, LIVE_SUCCESSOR_STAMP, SUPERSEDED_HEAD_STAMP\n")

    assert _lists_every_stamp(planted)

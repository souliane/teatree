"""Stopping a scan before its deadline is decided by one predicate, which alone reads the margin."""

import ast
from pathlib import Path

from tests.conformance._src_tree import SRC_DIR, parsed_modules

HOME = "loop/scanners/scan_deadline.py"
PREDICATE = "scan_deadline_near"
MARGIN = "SCAN_DEADLINE_MARGIN_SECONDS"


def _names_the_margin(node: ast.AST) -> bool:
    return (isinstance(node, ast.Name) and node.id == MARGIN) or (
        isinstance(node, ast.Attribute) and node.attr == MARGIN
    )


def _margin_readers(root: Path) -> set[str]:
    readers: set[str] = set()
    for path, tree in parsed_modules(root):
        name = str(path.relative_to(root))
        for function in ast.walk(tree):
            if not isinstance(function, ast.FunctionDef):
                continue
            if any(_names_the_margin(node) for node in ast.walk(function)):
                readers.add(f"{name}:{function.name}")
        if any(isinstance(node, ast.alias) and node.name == MARGIN for node in ast.walk(tree)):
            readers.add(f"{name}:import")
    return readers


def test_only_the_predicate_reads_the_margin() -> None:
    assert _margin_readers(SRC_DIR) == {f"{HOME}:{PREDICATE}"}


def test_the_scan_sees_a_second_predicate(tmp_path: Path) -> None:
    (tmp_path / "planted.py").write_text(
        f"from teatree.loop.scanners.scan_deadline import {MARGIN}\n"
        f"def near(deadline, now):\n    return now >= deadline - {MARGIN}\n",
        encoding="utf-8",
    )

    assert _margin_readers(tmp_path) == {"planted.py:near", "planted.py:import"}

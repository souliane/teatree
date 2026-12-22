"""Owner obligations read loop execution in one condition shared by all watch consumers."""

import ast
from pathlib import Path

from tests.conformance._src_tree import SRC_DIR, python_files


def _execution_readers(root: Path) -> set[str]:
    return {
        path.name
        for path in python_files(root)
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Attribute) and node.attr == "last_attempt_at"
    }


def test_one_owner_obligation_condition_reads_the_execution_stamp() -> None:
    assert _execution_readers(SRC_DIR / "owner_asks") == {"conditions.py"}

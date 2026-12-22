"""Both review replay entry points use the same head-level grading decision."""

import ast
from pathlib import Path

from tests.conformance._src_tree import python_files

_ROOT = Path(__file__).resolve().parents[2] / "src" / "teatree"


def _reads_review_error_pair(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call) or len(node.args) != 2:
        return False
    values = {ast.unparse(arg).split(".")[-1].strip("'").lower() for arg in node.args}
    return values == {"hold", "merge_safe"}


def test_review_error_counts_have_one_home() -> None:
    owners = {
        file.relative_to(_ROOT).as_posix()
        for directory in ("eval", "cli/eval")
        for file in python_files(_ROOT / directory)
        if any(_reads_review_error_pair(node) for node in ast.walk(ast.parse(file.read_text())))
    }
    assert owners == {"eval/review_decisions.py"}

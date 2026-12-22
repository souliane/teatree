"""Both forge verdicts use the default branch and upstream commit from a single observation."""

import ast

from tests.conformance._src_tree import SRC_DIR, parsed_file


def _default_branch_reads() -> set[str]:
    home = parsed_file(SRC_DIR / "utils/git_default_branch.py")
    return {node.name for node in home.body if isinstance(node, ast.FunctionDef)}


def _called_name(call: ast.Call) -> str | None:
    if isinstance(call.func, ast.Attribute):
        return call.func.attr
    return call.func.id if isinstance(call.func, ast.Name) else None


def test_the_default_branch_and_upstream_sha_are_read_together() -> None:
    tree = parsed_file(SRC_DIR / "loop/scanners/self_update_ci.py")
    branch_reads = _default_branch_reads()
    readers = {
        node.name
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef)
        and any(isinstance(item, ast.Call) and _called_name(item) in branch_reads for item in ast.walk(node))
    }
    rev_readers = {
        node.name
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef)
        and any(isinstance(item, ast.Constant) and item.value == "rev-parse" for item in ast.walk(node))
    }
    assert len(readers) == 1
    assert readers == rev_readers

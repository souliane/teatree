"""One comparison of the complete block protects a planned replacement and checks its read-back."""

import ast

from tests.conformance._src_tree import SRC_DIR, parsed_file


def test_replacement_checks_go_through_one_block_comparison() -> None:
    tree = parsed_file(SRC_DIR / "backends/notion/replace.py")
    callers = {
        function.name
        for function in ast.walk(tree)
        if isinstance(function, ast.FunctionDef)
        if any(
            isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "_segments"
            for node in ast.walk(function)
        )
    }
    assert callers == {"_block_state"}

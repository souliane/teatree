"""Automatic provisioning and the replacement step share one PostgreSQL format check."""

import ast

from tests.conformance._src_tree import SRC_DIR, parsed_modules


def test_project_dumps_are_inspected_in_one_place() -> None:
    inspectors = {
        str(path.relative_to(SRC_DIR))
        for path, tree in parsed_modules(SRC_DIR / "utils")
        for node in ast.walk(tree)
        if isinstance(node, ast.List)
        and [item.value for item in node.elts[:2] if isinstance(item, ast.Constant)] == ["pg_restore", "-l"]
    }
    assert inspectors == {"utils/db.py"}

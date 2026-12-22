"""The CLI and JSON report consume coverage.py's overall verdict."""

import ast

from tests.conformance._src_tree import SRC_DIR, parsed_modules


def test_no_report_or_renderer_compares_the_overall_floor_itself() -> None:
    deciders = [
        f"{path.relative_to(SRC_DIR)}:{comparison.lineno}"
        for path, tree in parsed_modules(SRC_DIR)
        for comparison in ast.walk(tree)
        if isinstance(comparison, ast.Compare)
        and any(isinstance(node, ast.Attribute) and node.attr == "overall_floor" for node in ast.walk(comparison))
    ]
    assert not deciders, deciders

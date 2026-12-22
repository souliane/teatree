"""One walker owns descendant coverage for the CLI and MCP snapshot reports."""

import ast

from tests.conformance._src_tree import SRC_DIR, parsed_file


def test_snapshot_report_has_one_descendant_reader() -> None:
    owners = {
        (path.name, method.name)
        for path in (SRC_DIR / "notion_snapshot").glob("*.py")
        for method in ast.walk(parsed_file(path))
        if isinstance(method, ast.FunctionDef)
        for node in ast.walk(method)
        if isinstance(node, ast.Attribute)
        and node.attr == "child_page_ids"
        and isinstance(node.value, ast.Attribute)
        and node.value.attr == "observation"
    }
    assert owners == {("report.py", "_child_page_ids")}

"""Public snapshot diff callers construct a measurement window through the same parser."""

import ast

from tests.conformance._src_tree import SRC_DIR, parsed_file


def test_snapshot_window_inputs_have_one_home() -> None:
    sources = [
        SRC_DIR / "ops/management/commands/notion.py",
        SRC_DIR / "seam_default/mcp_tools.py",
        *(SRC_DIR / "notion_snapshot").glob("*.py"),
    ]
    owners = [
        path.relative_to(SRC_DIR).as_posix()
        for path in sources
        for node in ast.walk(parsed_file(path))
        if isinstance(node, ast.Call) and ast.unparse(node.func).split(".")[-1] == "DiffWindow"
    ]
    assert owners == ["notion_snapshot/timespec.py"]

"""One publisher serializes the per-page capture history."""

import ast

from tests.conformance._src_tree import SRC_DIR, parsed_file


def test_snapshot_index_has_one_publisher() -> None:
    owners = [
        (source.name, method.name)
        for source in (SRC_DIR / "notion_snapshot").glob("*.py")
        for method in ast.walk(parsed_file(source))
        if isinstance(method, ast.FunctionDef)
        for node in ast.walk(method)
        if isinstance(node, ast.Dict)
        and {"page_id", "observations"} <= {key.value for key in node.keys if isinstance(key, ast.Constant)}
    ]
    assert owners == [("store.py", "_write_index")]

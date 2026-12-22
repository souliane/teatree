"""Page comments, block comments and replies use the same verified writer."""

import ast

from tests.conformance._src_tree import SRC_DIR, parsed_file


def test_notion_has_one_comment_writer() -> None:
    calls = [
        (source.name, method.name)
        for source in (SRC_DIR / "backends/notion").glob("*.py")
        for method in ast.walk(parsed_file(source))
        if isinstance(method, ast.FunctionDef)
        for node in ast.walk(method)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "post_comment"
    ]
    assert calls == [("comments.py", "_post")]

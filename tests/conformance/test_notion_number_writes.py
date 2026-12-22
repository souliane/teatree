"""The CLI preview and applied Notion property patch share the numeric wire format."""

import ast

from tests.conformance._src_tree import SRC_DIR, src_modules


def _number_writers(tree: ast.Module) -> set[str]:
    return {
        fn.name
        for fn in ast.walk(tree)
        if isinstance(fn, ast.FunctionDef)
        if any(
            isinstance(node, ast.Dict)
            and len(node.keys) == 1
            and isinstance(key := node.keys[0], ast.Constant)
            and key.value == "number"
            for node in ast.walk(fn)
        )
    }


def test_one_notion_writer_builds_a_numeric_property_patch() -> None:
    assert {
        (path.relative_to(SRC_DIR).as_posix(), name)
        for path, tree in src_modules()
        if "notion" in path.relative_to(SRC_DIR).as_posix()
        for name in _number_writers(tree)
    } == {("backends/notion/properties.py", "_number_write")}

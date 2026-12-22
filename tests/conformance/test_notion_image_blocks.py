"""Every document write builds image blocks through the same Markdown builder."""

import ast
from pathlib import Path

from tests.conformance._src_tree import python_files


def test_the_markdown_builder_is_the_only_notion_image_block_writer() -> None:
    source = Path(__file__).resolve().parents[2] / "src/teatree"
    locations = {
        module.relative_to(source).as_posix()
        for folder in ("backends/notion", "cli")
        for module in python_files(source / folder)
        for node in ast.walk(ast.parse(module.read_text()))
        if isinstance(node, ast.Dict)
        and any(
            isinstance(key, ast.Constant)
            and key.value == "type"
            and isinstance(value, ast.Constant)
            and value.value == "image"
            for key, value in zip(node.keys, node.values, strict=True)
        )
    }
    assert locations == {"backends/notion/blocks.py"}

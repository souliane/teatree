"""Section publishing has one place that aligns existing block IDs with Markdown."""

import ast

from tests.conformance._src_tree import SRC_DIR, parsed_file


def test_section_blocks_are_aligned_in_one_place() -> None:
    owners = [
        path.name
        for path in (SRC_DIR / "backends/notion").glob("*.py")
        for call in ast.walk(parsed_file(path))
        if isinstance(call, ast.Call) and ast.unparse(call.func).split(".")[-1] == "SequenceMatcher"
    ]
    assert owners == ["section_blocks.py"]

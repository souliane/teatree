"""Per-diff coverage and inline review share the new-file line counter."""

import ast

from tests.conformance._src_tree import REPO_ROOT, parsed_file


def test_diff_coverage_uses_the_shared_added_lines_and_has_no_local_hunk_parser() -> None:
    file = REPO_ROOT / "src/teatree/utils/diff_coverage.py"
    assert "added_lines_by_file" in {
        alias.name
        for node in parsed_file(file).body
        if isinstance(node, ast.ImportFrom) and node.module == "teatree.utils.unified_diff"
        for alias in node.names
    }
    assert "@@ -" not in file.read_text()

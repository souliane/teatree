"""GitHub replay fetches check-suite collections through the same paginator as reviews."""

import ast

from tests.conformance._src_tree import REPO_ROOT, parsed_file


def test_a_check_suite_listing_cannot_fall_back_to_a_single_page_read() -> None:
    scanner = parsed_file(REPO_ROOT / "src/teatree/loop/scanners/github_replay.py")
    reads = [
        node.func.attr
        for node in ast.walk(scanner)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and any("check-suites" in ast.unparse(arg) for arg in node.args)
    ]
    assert reads == ["get_json_paginated"]

"""Notion list reads interpret the API continuation in one place."""

import ast

from tests.conformance._src_tree import SRC_DIR, parsed_file, python_files


def test_only_the_shared_paginator_interprets_notion_continuations() -> None:
    notion = SRC_DIR / "backends/notion"
    owners = {
        module.name
        for module in python_files(notion)
        for node in ast.walk(parsed_file(module))
        if isinstance(node, ast.Constant) and node.value in {"has_more", "next_cursor"}
    }
    assert owners == {"pagination.py"}

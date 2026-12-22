"""Only the recorded coverage reason may claim that capture history is absent."""

import ast

from tests.conformance._src_tree import SRC_DIR, parsed_file


def test_snapshot_renderers_do_not_infer_missing_history_from_a_title() -> None:
    claims = [
        path.name
        for path in (SRC_DIR / "notion_snapshot").glob("*_report.py")
        for node in ast.walk(parsed_file(path))
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and "never captured" in node.value.casefold()
    ]
    assert claims == []


def test_both_report_formats_share_the_requested_window_fields() -> None:
    sources = SRC_DIR / "notion_snapshot"
    owners = {
        path.name
        for path in [*sources.glob("*_report.py"), *sources.glob("*_fields.py")]
        for node in ast.walk(parsed_file(path))
        if isinstance(node, ast.Attribute) and node.attr == "until"
    }
    assert owners == {"report_fields.py"}

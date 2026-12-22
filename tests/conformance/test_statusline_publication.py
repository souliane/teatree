"""Freshness follows one successful publication for either tick path."""

import ast

from tests.conformance._src_tree import REPO_ROOT, parsed_file


def test_render_phase_stamps_freshness_once_after_the_status_line_is_published() -> None:
    tree = parsed_file(REPO_ROOT / "src/teatree/loop/phases/render.py")
    phase = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "render_phase")
    calls = sorted(
        (node.lineno, node.func.id)
        for node in ast.walk(phase)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in {"render", "_write_tick_meta"}
    )
    assert [name for _, name in calls] == ["render", "_write_tick_meta"]

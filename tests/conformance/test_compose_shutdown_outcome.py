"""Compose stop and down must share the command outcome and timeout policy."""

import ast

from tests.conformance._src_tree import SRC_DIR, parsed_file


def test_compose_shutdown_has_one_command_runner() -> None:
    tree = parsed_file(SRC_DIR / "core/runners/worktree_start.py")
    shutdown = {node.name: node for node in tree.body if isinstance(node, ast.FunctionDef)}
    for operation in ("docker_compose_down",):
        calls = {
            node.func.id
            for node in ast.walk(shutdown[operation])
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
        }
        assert "_run_compose_shutdown" in calls
        assert "run_allowed_to_fail" not in calls

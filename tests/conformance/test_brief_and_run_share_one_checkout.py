"""A maker brief describes the checkout its run executes in: both read ``task_checkout_path``."""

import ast

from tests.conformance._src_tree import SRC_DIR


def test_the_brief_reads_the_task_checkout_and_never_the_first_recorded_row() -> None:
    tree = ast.parse((SRC_DIR / "agents/dispatch_preflight.py").read_text(encoding="utf-8"))
    called = {ast.unparse(node.func) for node in ast.walk(tree) if isinstance(node, ast.Call)}

    assert "task_checkout_path" in called
    assert "dispatch_worktree_path" not in called

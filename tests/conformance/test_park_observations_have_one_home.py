"""Park counters count all observations in their own selected rows."""

import ast

from tests.conformance._src_tree import every_src_module


def test_repeated_park_arithmetic_belongs_to_the_attempt_queryset() -> None:
    readers = {
        "agents/own_pr_review_head.py",
        "agents/runner_outcomes.py",
        "agents/usage_window.py",
        "agent_sandbox/dispatch_settlement.py",
        "core/sandbox_slot_wait.py",
        "cli/doctor/checks_reconciliation.py",
        "core/factory/log_search.py",
        "core/worktree/checkout_fence.py",
        "core/models/task_repair_queries.py",
    }
    home = "core/models/task_attempt.py"
    counted = set()
    for path, tree in every_src_module():
        relative = path.removeprefix("teatree/")
        if relative == home:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
                assert not any(
                    isinstance(side, ast.Attribute) and side.attr == "park_repeats" for side in (node.left, node.right)
                ), path
            if isinstance(node, ast.Attribute) and node.attr == "park_observations":
                counted.add(relative)
            if not isinstance(node, ast.Call):
                continue
            name = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
            if name in {"Sum", "values_list"}:
                assert not any(isinstance(arg, ast.Constant) and arg.value == "park_repeats" for arg in node.args), path
    assert readers <= counted

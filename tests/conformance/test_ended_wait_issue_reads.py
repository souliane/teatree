"""The ended-wait sweep has one owner for issue reads and one freshness check for retirement and retry."""

import ast

from tests.conformance._src_tree import SRC_DIR, every_src_module


def test_the_ended_wait_issue_read_has_one_owner() -> None:
    owners = {
        name
        for name, tree in every_src_module()
        if any(
            isinstance(node, ast.Constant) and node.value == "factory_started_ticket_ended_wait_read"
            for node in ast.walk(tree)
        )
    }
    assert owners == {"teatree/started_tickets/ended_wait.py"}


def test_closed_issue_retirement_uses_the_same_freshness_rule_as_retry() -> None:
    path = SRC_DIR / "started_tickets/ended_wait.py"
    tree = ast.parse(path.read_text())
    closed = next(
        node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "left_to_the_usual_rules"
    )
    assert any(
        isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "read_is_fresh"
        for node in ast.walk(closed)
    )

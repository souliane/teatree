"""An admin's words that pick none of a card's options are handed over and recorded in one home.

``ORDER_KEY`` marks a card settled as the admin's order. Only the hand-over home writes it, and the standing order,
which settles a card under a recorded grant rather than on words just typed.
"""

import ast

from tests.conformance._src_tree import every_src_module

WRITERS = {"teatree/core/answering/card_order.py", "teatree/core/answering/standing_order.py"}


def _writes_the_order(tree: ast.Module) -> bool:
    for node in ast.walk(tree):
        targets = node.targets if isinstance(node, ast.Assign) else []
        if any(isinstance(target, ast.Subscript) and _is_order_key(target.slice) for target in targets):
            return True
        if isinstance(node, ast.Dict) and any(key is not None and _is_order_key(key) for key in node.keys):
            return True
    return False


def _is_order_key(node: ast.expr) -> bool:
    return isinstance(node, ast.Name) and node.id == "ORDER_KEY"


def test_only_the_hand_over_home_records_a_card_settled_as_an_order() -> None:
    assert {path for path, tree in every_src_module() if _writes_the_order(tree)} == WRITERS

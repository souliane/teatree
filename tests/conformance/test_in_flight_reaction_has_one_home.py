"""The confirmed in-flight reaction is defined in ``loop/slack_answer/in_flight.py`` only."""

import ast

from tests.conformance._src_tree import SRC_DIR, parsed_modules

HOME = "loop/slack_answer/in_flight.py"


def _confirms_an_in_flight_reaction(tree: ast.AST) -> bool:
    nodes = list(ast.walk(tree))
    reacts_in_flight = any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "react"
        and any(
            keyword.arg == "emoji" and isinstance(keyword.value, ast.Attribute) and keyword.value.attr == "IN_FLIGHT"
            for keyword in node.keywords
        )
        for node in nodes
    )
    tolerates_a_repeat = any(isinstance(node, ast.Constant) and node.value == "already_reacted" for node in nodes)
    return reacts_in_flight and tolerates_a_repeat


def test_only_the_home_confirms_an_in_flight_reaction() -> None:
    confirming = {
        path.relative_to(SRC_DIR).as_posix()
        for path, tree in parsed_modules(SRC_DIR)
        if _confirms_an_in_flight_reaction(tree)
    }

    assert confirming == {HOME}

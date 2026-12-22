"""A loop override is lifted on a card's answer in one place, ``Loop.objects.lift_override``, under one admin rule."""

import ast

from tests.conformance._src_tree import every_src_module

_WRITERS = {
    ("teatree/core/admin.py", "save_model"),
    ("teatree/core/management/commands/loop_state.py", "override"),
    ("teatree/core/models/loop.py", "lift_override"),
}
_LIFTERS = {
    ("teatree/loop/scanners/override_lift.py", "_lifted"),
    ("teatree/owner_asks/cards.py", "_settle_order"),
}
_PLANTED = """
def lift_on_tap(row):
    if row.answered_by_an_admin:
        Loop.objects.set_manual_override(row.loop, runs=None)
"""


def _callers(tree: ast.Module, method: str) -> set[str]:
    return {
        function.name
        for function in ast.walk(tree)
        if isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef)
        for node in ast.walk(function)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == method
    }


def _sites(method: str) -> set[tuple[str, str]]:
    return {(path, name) for path, tree in every_src_module() for name in _callers(tree, method)}


def test_only_the_persons_command_and_the_one_lift_write_the_manual_layer() -> None:
    assert _sites("set_manual_override") == _WRITERS


def test_the_one_lift_is_reached_from_the_two_cards_about_an_override() -> None:
    assert _sites("lift_override") == _LIFTERS


def test_the_one_lift_reads_the_one_admin_rule() -> None:
    lift = next(tree for path, tree in every_src_module() if path == "teatree/core/models/loop.py")
    [function] = [node for node in ast.walk(lift) if isinstance(node, ast.FunctionDef) and node.name == "lift_override"]

    assert any(isinstance(node, ast.Name) and node.id == "_chosen_by_an_admin" for node in ast.walk(function))


def test_a_planted_second_lift_is_seen() -> None:
    assert _callers(ast.parse(_PLANTED), "set_manual_override") == {"lift_on_tap"}

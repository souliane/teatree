"""An admission-hold row is written by ``record_admission_hold`` alone; elsewhere its prefix only filters rows."""

import ast

from tests.conformance._src_tree import every_src_module

HOME = ("teatree/core/models/task_attempt_park.py", "record_admission_hold")
_PREFIX = "ADMISSION_HELD_PREFIX"
_PREFIX_TEXT = "admission_held: "


def _builds_a_hold(node: ast.AST) -> bool:
    if isinstance(node, ast.JoinedStr):
        parts = node.values
    elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        parts = [node.left, node.right]
    else:
        return False
    return any(
        (isinstance(part, ast.FormattedValue) and _names_the_prefix(part.value))
        or _names_the_prefix(part)
        or (isinstance(part, ast.Constant) and isinstance(part.value, str) and _PREFIX_TEXT in part.value)
        for part in parts
    )


def _names_the_prefix(node: ast.AST) -> bool:
    return (isinstance(node, ast.Name) and node.id == _PREFIX) or (
        isinstance(node, ast.Attribute) and node.attr == _PREFIX
    )


def _hold_writers() -> set[tuple[str, str]]:
    writers = set()
    for path, tree in every_src_module():
        for function in ast.walk(tree):
            if not isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            lookups = {
                id(node.value)
                for node in ast.walk(function)
                if isinstance(node, ast.keyword) and node.arg is not None and "__" in node.arg
            }
            if any(_builds_a_hold(node) and id(node) not in lookups for node in ast.walk(function)):
                writers.add((path, function.name))
    return writers


def test_only_the_home_writes_an_admission_hold_row() -> None:
    assert _hold_writers() == {HOME}

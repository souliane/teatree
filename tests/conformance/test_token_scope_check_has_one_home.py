"""A forge token's account and scopes are compared in one place: ``introspect.minimum_refusal``."""

import ast
from collections.abc import Iterator
from pathlib import Path

from tests.conformance._src_tree import SRC_DIR, parsed_file, python_files

HOME = SRC_DIR / "forge_identity" / "introspect.py"
HOME_FUNCTION = "minimum_refusal"
_FIELDS = frozenset({"account", "scopes"})
_SET_RELATIONS = frozenset(
    {"isdisjoint", "issubset", "issuperset", "intersection", "difference", "symmetric_difference", "union"}
)
_SET_OPERATORS = (ast.BitAnd, ast.BitOr, ast.BitXor, ast.Sub)


def _is_token_field(node: ast.AST) -> bool:
    if not isinstance(node, ast.Attribute) or node.attr not in _FIELDS:
        return False
    holder = node.value
    return (isinstance(holder, ast.Name) and holder.id == "facts") or (
        isinstance(holder, ast.Attribute) and holder.attr == "facts"
    )


def _operands(node: ast.AST) -> list[ast.expr]:
    if isinstance(node, ast.Compare):
        return [node.left, *node.comparators]
    if isinstance(node, ast.BinOp) and isinstance(node.op, _SET_OPERATORS):
        return [node.left, node.right]
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in _SET_RELATIONS:
        return [node.func.value, *node.args]
    return []


def _token_checks(node: ast.AST, owner: str) -> Iterator[tuple[str, int]]:
    for child in ast.iter_child_nodes(node):
        if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef):
            yield from _token_checks(child, child.name)
            continue
        if isinstance(child, ast.expr) and any(
            _is_token_field(part) for operand in _operands(child) for part in ast.walk(operand)
        ):
            yield owner, child.lineno
        yield from _token_checks(child, owner)


def _checks_in(path: Path) -> list[tuple[str, int]]:
    return list(_token_checks(parsed_file(path), "<module>"))


def test_no_module_compares_a_token_s_account_or_scopes_outside_the_home() -> None:
    elsewhere = [
        f"{path.relative_to(SRC_DIR).as_posix()}:{line} in {owner}"
        for path in python_files(SRC_DIR)
        for owner, line in _checks_in(path)
        if (path, owner) != (HOME, HOME_FUNCTION)
    ]

    assert elsewhere == []


def test_the_home_is_seen_comparing_the_account_and_the_scopes() -> None:
    assert {owner for owner, _ in _checks_in(HOME)} == {HOME_FUNCTION}
    assert len(_checks_in(HOME)) >= len(_FIELDS)

"""The rows the shared run count leaves out (loop-created rows, the owner's conversation) are decided in one module."""

import ast
from pathlib import Path

import pytest

import teatree
from tests.conformance._src_tree import python_files

ROOT = Path(teatree.__file__).parent
HOME = "core/managers_admission.py"
LEFT_OUT = frozenset({"loop_lane_q", "SeatedApart", "COORDINATING_PHASE"})


def _names(node: ast.AST) -> set[str]:
    return {
        name
        for child in ast.walk(node)
        if (name := child.id if isinstance(child, ast.Name) else child.attr if isinstance(child, ast.Attribute) else "")
    }


def _left_out_by_hand(tree: ast.Module) -> list[int]:
    return [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Invert) and _names(node.operand) & LEFT_OUT
    ]


def test_only_the_home_leaves_a_row_out_of_the_shared_run_count() -> None:
    found = [
        f"{rel}:{line}"
        for path in python_files(ROOT)
        if (rel := path.relative_to(ROOT).as_posix()) != HOME
        for line in _left_out_by_hand(ast.parse(path.read_text(encoding="utf-8")))
    ]

    assert found == []


@pytest.mark.parametrize(
    "planted",
    [
        "shared = ~loop_lane_q()",
        "rows = rows.filter(~managers_admission.SeatedApart.coordinating())",
        "rows = rows.filter(~Q(phase__in=phase_spellings(COORDINATING_PHASE)))",
    ],
)
def test_the_pin_sees_a_second_spelling(planted: str) -> None:
    assert _left_out_by_hand(ast.parse(planted)) == [1]

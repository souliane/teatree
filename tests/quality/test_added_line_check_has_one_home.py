# test-path: cross-cutting
"""Fitness function: whether a line is an added line of a patch is decided in ``unified_diff.py`` only.

Each forge anchors an inline comment only on an added line, so GitHub, GitLab and the nit lane must agree on it.
The scan flags a membership test against ``added_lines(...)``, directly or through a name bound to it.
"""

import ast
from pathlib import Path

_SRC = Path(__file__).resolve().parents[2] / "src" / "teatree"
_HOME = "utils/unified_diff.py"


def _calls_added_lines(node: ast.expr | None) -> bool:
    func = node.func if isinstance(node, ast.Call) else None
    return (isinstance(func, ast.Name) and func.id == "added_lines") or (
        isinstance(func, ast.Attribute) and func.attr == "added_lines"
    )


def _bound_to_added_lines(tree: ast.AST) -> set[str]:
    bound: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and _calls_added_lines(node.value):
            bound.update(target.id for target in node.targets if isinstance(target, ast.Name))
        elif (
            isinstance(node, (ast.AnnAssign, ast.NamedExpr))
            and isinstance(node.target, ast.Name)
            and _calls_added_lines(node.value)
        ):
            bound.add(node.target.id)
    return bound


def _checks_an_added_line(source: str) -> bool:
    tree = ast.parse(source)
    bound = _bound_to_added_lines(tree)
    return any(
        isinstance(node, ast.Compare)
        and any(isinstance(op, (ast.In, ast.NotIn)) for op in node.ops)
        and any(
            _calls_added_lines(side) or (isinstance(side, ast.Name) and side.id in bound) for side in node.comparators
        )
        for node in ast.walk(tree)
    )


def _checking_modules() -> set[str]:
    return {
        str(path.relative_to(_SRC))
        for path in _SRC.rglob("*.py")
        if _checks_an_added_line(path.read_text(encoding="utf-8"))
    }


def test_only_the_home_checks_whether_a_line_is_an_added_line() -> None:
    assert _checking_modules() == {_HOME}


def test_the_scan_sees_every_hand_rolled_spelling() -> None:
    planted = (
        "ok = line in added_lines(patch)",
        "ok = line not in unified_diff.added_lines(patch)",
        "added = added_lines(patch)\nok = line in added",
        "if (added := added_lines(patch)) and line in added: pass",
    )
    assert all(_checks_an_added_line(source) for source in planted)
    assert not _checks_an_added_line("ok = is_added_line(patch, line)")

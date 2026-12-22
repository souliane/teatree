"""Each rule about a subscription login's usage windows is stated once."""

import ast
from collections.abc import Iterator
from pathlib import Path

from tests.conformance._src_tree import SRC_DIR, src_modules

_PARSER = SRC_DIR / "llm" / "rate_limits.py"
_HOME = SRC_DIR / "account_headroom.py"
_FIVE_HOUR_NAMES = {"utilization_5h", "unified_5h_utilization"}
_LIMIT_NAMES = {"UTILIZATION_5H_LIMIT", "UTILIZATION_7D_LIMIT", "WARNING_5H", "WARNING_7D"}


def _name_of(node: ast.AST) -> str:
    return node.attr if isinstance(node, ast.Attribute) else node.id if isinstance(node, ast.Name) else ""


def _outside(home: Path) -> Iterator[tuple[Path, ast.AST]]:
    for path, tree in src_modules():
        if path != home:
            yield from ((path, node) for node in ast.walk(tree))


def test_only_the_parser_reads_five_hour_headers_and_marks_a_login_unlimited() -> None:
    offenders = [
        f"{path.relative_to(SRC_DIR)}:{node.lineno}"
        for path, node in _outside(_PARSER)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and ("unified-5h" in node.value or node.value == "no_limit")
    ]
    assert offenders == []


def test_only_the_home_decides_whether_the_five_hour_window_was_read() -> None:
    offenders = [
        f"{path.relative_to(SRC_DIR)}:{node.lineno}"
        for path, node in _outside(_HOME)
        if isinstance(node, ast.Compare)
        and _name_of(node.left) in _FIVE_HOUR_NAMES
        and isinstance(node.ops[0], ast.Is | ast.IsNot)
    ]
    assert offenders == []


def test_only_the_home_states_the_exhaustion_limits() -> None:
    offenders = [
        f"{path.relative_to(SRC_DIR)}:{node.lineno}"
        for path, node in _outside(_HOME)
        if isinstance(node, ast.Assign) and any(_name_of(target) in _LIMIT_NAMES for target in node.targets)
    ]
    assert offenders == []

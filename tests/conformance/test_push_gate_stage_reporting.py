"""The push gate owns the stage verdicts presented to the operator."""

import ast

from tests.conformance._src_tree import SRC_DIR, src_modules


def test_only_the_push_gate_renders_a_stage_status_line() -> None:
    duplicates = [
        f"{path.relative_to(SRC_DIR)}:{node.lineno}"
        for path, tree in src_modules()
        if path != SRC_DIR / "quality/push_gate.py"
        for node in ast.walk(tree)
        if isinstance(node, ast.JoinedStr)
        and node.values
        and isinstance(node.values[0], ast.Constant)
        and node.values[0].value in {"ast-grep: ", "doctest: "}
    ]
    assert duplicates == []

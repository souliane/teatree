"""Whether every blocking finding of a review rests on given bases is answered in finding_standard only."""

import ast
from pathlib import Path

from tests.conformance._src_tree import SRC_DIR, python_files

HOME = "core/models/finding_standard.py"


def _reads_a_basis(node: ast.AST) -> bool:
    return any(
        (isinstance(inner, ast.Attribute) and inner.attr == "basis")
        or (isinstance(inner, ast.Name) and inner.id == "restates_a_plan_row")
        for inner in ast.walk(node)
    )


def _decides_on_bases(root: Path) -> set[str]:
    return {
        str(path.relative_to(root))
        for path in python_files(root)
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "all"
        and _reads_a_basis(node)
    }


def test_only_finding_standard_decides_that_a_hold_rests_on_given_bases() -> None:
    assert _decides_on_bases(SRC_DIR) == {HOME}


def test_the_scan_sees_a_second_definition(tmp_path: Path) -> None:
    (tmp_path / "home.py").write_text("all(f.basis == B for f in blocking)\n", encoding="utf-8")
    (tmp_path / "copy.py").write_text("all(restates_a_plan_row(f) for f in blocking)\n", encoding="utf-8")
    (tmp_path / "other.py").write_text(
        "any(f.basis for f in blocking)\nall(f.kind for f in blocking)\n", encoding="utf-8"
    )

    assert _decides_on_bases(tmp_path) == {"home.py", "copy.py"}

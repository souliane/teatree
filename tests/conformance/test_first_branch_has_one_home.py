"""A ticket that records no branch gets one in one place: ``first_branch`` in ``core/intake/ticket_branch.py``."""

import ast
from pathlib import Path

from tests.conformance._src_tree import SRC_DIR, parsed_modules

HOME = "core/intake/ticket_branch.py"


def _mints(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    called = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
    return called == "build_branch_name"


def _minters(root: Path) -> set[str]:
    return {str(path.relative_to(root)) for path, tree in parsed_modules(root) if any(map(_mints, ast.walk(tree)))}


def test_only_the_first_branch_decision_mints_a_new_branch_name() -> None:
    assert _minters(SRC_DIR) == {HOME}


def test_the_scan_sees_a_second_minter(tmp_path: Path) -> None:
    (tmp_path / "direct.py").write_text("branch = build_branch_name(repos, number, text)\n", encoding="utf-8")
    (tmp_path / "dotted.py").write_text(
        "branch = ticket_branch.build_branch_name(repos, number, text)\n", encoding="utf-8"
    )
    (tmp_path / "named_only.py").write_text("from x import build_branch_name\n", encoding="utf-8")

    assert _minters(tmp_path) == {"direct.py", "dotted.py"}

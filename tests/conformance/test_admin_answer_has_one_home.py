"""Whether an admin answered a card, not a policy default, has one home: ``DeferredQuestion.answered_by_an_admin``."""

import ast
from pathlib import Path

from tests.conformance._src_tree import python_files

SRC = Path(__file__).resolve().parents[2] / "src"
HOME = "teatree/core/models/deferred_question.py"
_RULE = {"answered_on_owner_channel", "POLICY"}


def _names(node: ast.AST) -> set[str]:
    return {
        name
        for inner in ast.walk(node)
        if (name := getattr(inner, "attr", None) or getattr(inner, "id", None)) is not None
    }


def _spelling_the_rule(root: Path) -> set[str]:
    return {
        str(path.relative_to(root))
        for path in python_files(root)
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.BoolOp) and _names(node) >= _RULE
    }


def test_only_the_model_says_whether_an_admin_answered() -> None:
    assert _spelling_the_rule(SRC) == {HOME}


def test_the_scan_sees_a_second_definition(tmp_path: Path) -> None:
    (tmp_path / "kept.py").write_text(
        "ok = row.answered_on_owner_channel and row.resolved_via != DeferredQuestion.ResolvedVia.POLICY\n",
        encoding="utf-8",
    )
    (tmp_path / "refused.py").write_text(
        "if not row.answered_on_owner_channel or row.resolved_via == ResolvedVia.POLICY:\n    pass\n",
        encoding="utf-8",
    )

    assert _spelling_the_rule(tmp_path) == {"kept.py", "refused.py"}

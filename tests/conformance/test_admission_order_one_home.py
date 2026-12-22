"""Every reader that scores waiting tasks orders them with the one admission order, so intake, claim and work-next agree."""

import ast
from pathlib import Path

from tests.conformance._src_tree import SRC_DIR, parsed_modules

HOME = "core/admission_priority.py"
SCORE = "admission_priority_annotations"
ORDERS = {"ADMISSION_ORDER", "admission_claim_order"}


def _names(tree: ast.AST) -> set[str]:
    return {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}


def _scoring_without_the_order(root: Path) -> set[str]:
    return {
        str(path.relative_to(root))
        for path, tree in parsed_modules(root)
        if str(path.relative_to(root)) != HOME and SCORE in (names := _names(tree)) and not names & ORDERS
    }


def _order_definitions(root: Path) -> set[str]:
    return {
        str(path.relative_to(root))
        for path, tree in parsed_modules(root)
        for node in ast.walk(tree)
        if isinstance(node, ast.Assign | ast.AnnAssign)
        for target in (node.targets if isinstance(node, ast.Assign) else [node.target])
        if isinstance(target, ast.Name) and target.id == "ADMISSION_ORDER"
    }


def test_no_reader_scores_tasks_and_orders_them_its_own_way() -> None:
    assert _scoring_without_the_order(SRC_DIR) == set()


def test_the_order_is_defined_once() -> None:
    assert _order_definitions(SRC_DIR) == {HOME}


def test_the_scan_sees_a_reader_with_its_own_order(tmp_path: Path) -> None:
    (tmp_path / "own.py").write_text(
        "rows = Task.objects.annotate(**admission_priority_annotations()).order_by('pk')\n", encoding="utf-8"
    )

    assert _scoring_without_the_order(tmp_path) == {"own.py"}

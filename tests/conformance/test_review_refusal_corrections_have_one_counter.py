"""A review refusal's correction budget is counted in one place: no other module counts refusals or names a cap."""

import ast
from pathlib import Path

from teatree.loop import transient_requeue_correction
from tests.conformance._src_tree import python_files

SRC = Path(__file__).resolve().parents[2] / "src" / "teatree"
HOME = SRC / "loop" / "transient_requeue_correction.py"
CAPS = ("ANTI_VACUITY_CORRECTIONS", "COMMENT_CHECK_CORRECTIONS")
PREDICATES = ("is_comment_check_refusal", "ANTI_VACUITY_REFUSAL_PREFIX")


def _refusal_counts(tree: ast.Module) -> list[int]:
    """Lines that sum over attempts with a refusal predicate: a second counter of the same budget."""
    return [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and getattr(node.func, "id", "") == "sum"
        and any(isinstance(part, ast.Name | ast.Attribute) and _names(part) in PREDICATES for part in ast.walk(node))
    ]


def _names(node: ast.Name | ast.Attribute) -> str:
    return node.id if isinstance(node, ast.Name) else node.attr


def _caps(tree: ast.Module) -> list[int]:
    return [
        node.lineno for node in ast.walk(tree) if isinstance(node, ast.Name | ast.Attribute) and _names(node) in CAPS
    ]


def _second_homes(tree: ast.Module) -> list[int]:
    return [*_refusal_counts(tree), *_caps(tree)]


def test_only_the_correction_module_counts_review_refusals_or_names_their_caps() -> None:
    found = [
        f"{path.relative_to(SRC)}:{line}"
        for path in python_files(SRC)
        if path != HOME
        for line in _second_homes(ast.parse(path.read_text(encoding="utf-8")))
    ]

    assert found == []
    assert (
        transient_requeue_correction.ANTI_VACUITY_CORRECTIONS,
        transient_requeue_correction.COMMENT_CHECK_CORRECTIONS,
    ) == (2, 3)


def test_the_scan_sees_a_planted_second_counter() -> None:
    planted = ast.parse("sum(is_comment_check_refusal(a.error) for a in attempts) <= COMMENT_CHECK_CORRECTIONS\n")

    assert (_refusal_counts(planted), _caps(planted)) == ([1], [1])

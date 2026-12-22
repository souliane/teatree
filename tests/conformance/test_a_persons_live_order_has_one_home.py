"""A person's live order is read and spent in core/answering/on_behalf_order.py; no overlay module does it by hand."""

import ast
from pathlib import Path

from tests._factory_owned import instance_sources

SRC = Path(__file__).resolve().parents[2] / "src" / "teatree"
PLANTED = """
def spend(row):
    order = OnBehalfApproval.objects.filter(consumed_at__isnull=True).first()
    order.consumed_at = now()
"""


def _hand_reads_or_spends(tree: ast.AST) -> bool:
    names_the_model = any(isinstance(node, ast.Name) and node.id == "OnBehalfApproval" for node in ast.walk(tree))
    touches_consumption = any(
        (isinstance(node, ast.keyword) and (node.arg or "").startswith("consumed_at"))
        or (isinstance(node, ast.Attribute) and node.attr == "consumed_at" and isinstance(node.ctx, ast.Store))
        for node in ast.walk(tree)
    )
    return names_the_model and touches_consumption


def test_the_detector_finds_a_planted_hand_spend() -> None:
    assert _hand_reads_or_spends(ast.parse(PLANTED))


def test_no_overlay_module_filters_or_spends_a_live_order_itself() -> None:
    offenders = sorted(
        str(path.relative_to(SRC))
        for path in instance_sources()
        if "migrations" not in path.parts and _hand_reads_or_spends(ast.parse(path.read_text(encoding="utf-8")))
    )

    assert offenders == []

"""A repository's merge rules are judged in one module, so a second guardrail cannot decide the merge differently."""

import ast

from tests.conformance._src_tree import every_src_module

_HOME = "teatree/merge_gates/merge_rules.py"
_JUDGED_FACTS = frozenset({"has_blockers", "ticket_review_state", "approver_count", "get_partner_channels"})
_CALLER = "teatree/seam_default/review_facet.py"


def _judges(tree: ast.Module) -> bool:
    return any(
        isinstance(node, ast.Attribute) and node.attr in _JUDGED_FACTS and isinstance(node.ctx, ast.Load)
        for node in ast.walk(tree)
    )


def _asks_the_judge(tree: ast.Module) -> bool:
    return any(
        isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "judge_merge"
        for node in ast.walk(tree)
    )


def test_only_the_merge_rules_module_reads_what_the_rules_judge() -> None:
    assert sorted(path for path, tree in every_src_module() if _judges(tree)) == sorted({_HOME, _CALLER})


def test_only_the_overlay_merge_guard_asks_the_judge() -> None:
    assert [path for path, tree in every_src_module() if _asks_the_judge(tree)] == [_CALLER]


def test_the_pin_sees_a_second_judge() -> None:
    assert _judges(ast.parse("def guard(ctx):\n    return ctx.has_blockers"))
    assert _asks_the_judge(ast.parse("judge_merge(ctx, partner_channels=(), reads=reads, in_thread=True)"))

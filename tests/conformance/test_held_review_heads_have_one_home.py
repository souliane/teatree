"""Whether a fix round moved the checkouts a held code review judged is decided in ``self_review_blocks`` only."""

import ast

from tests.conformance._src_tree import SRC_DIR, parsed_modules

HOME = "core/models/self_review_blocks.py"
DECIDERS = frozenset(
    {"moved_head", "ended_where_it_began", "round_changed_nothing", "_judged_checkouts", "_head_when_queued"}
)
_HEAD_READERS = frozenset({"head_at", "worktree_head_sha", "worktree_holding", "delivery_head_sha"})
_HELD_HEADS = frozenset({"reviewed_sha", "reviewed_heads"})
# Each of these reads a live head beside a review's head for a question of its own, never "did the round move it".
_OTHER_QUESTIONS = frozenset(
    {
        "loop/stuck_ticket_redispatch.py",
        "core/models/task_checkout.py",
    }
)
_REVIEW_HEAD_READERS = frozenset({"head_of", "judged"})


def _called(tree: ast.AST) -> set[str]:
    return {
        node.func.id if isinstance(node.func, ast.Name) else node.func.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name | ast.Attribute)
    }


def test_the_held_heads_deciders_are_defined_in_their_home_only() -> None:
    defined = {
        f"{path.relative_to(SRC_DIR)}:{node.name}"
        for path, tree in parsed_modules(SRC_DIR)
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name in DECIDERS
    }

    assert defined == {f"{HOME}:{name}" for name in DECIDERS}


def _reads_a_live_head(tree: ast.AST) -> bool:
    return bool(_called(tree) & _HEAD_READERS) or any(
        isinstance(node, ast.Constant) and node.value == "rev-parse" for node in ast.walk(tree)
    )


def _reads_a_held_head(tree: ast.AST) -> bool:
    attributes = {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
    return bool(attributes & _HELD_HEADS or _called(tree) & _REVIEW_HEAD_READERS)


def test_no_new_module_compares_a_live_checkout_head_with_a_reviews_held_head() -> None:
    comparing = {
        str(path.relative_to(SRC_DIR))
        for path, tree in parsed_modules(SRC_DIR)
        if _reads_a_live_head(tree) and _reads_a_held_head(tree)
    }

    assert comparing == {HOME, *_OTHER_QUESTIONS}

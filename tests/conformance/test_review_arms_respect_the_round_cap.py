"""Every path that arms a review also asks the round cap — the arm-by-arm gap.

The cap (``report_exhausted_review_rounds``) is one seam, but each review arm has to CALL it.
The two arming primitives are ``SelfPrReviewClaim.claim`` (the self-PR arm) and
``AutoReviewDispatch.enqueue`` (``review_arming.arm_review``, which the sweep and a pushed head share),
so the walk keys on both: a function anywhere under ``src/teatree`` that calls either must also call
the cap, and a new arm cannot ship without it. The owner's own order to review is theirs to give, so it
is the one arm the cap does not stop.
"""

import ast
from collections.abc import Iterator

from tests.conformance._src_tree import SRC_DIR, src_modules

_CAP = "report_exhausted_review_rounds"
_OWNER_ORDERED = "core/answering/on_behalf_order.py::start_review"


def _called_names(function: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
    return {
        node.func.attr if isinstance(node.func, ast.Attribute) else node.func.id
        for node in ast.walk(function)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute | ast.Name)
    }


_ARMING_PRIMITIVES = {("SelfPrReviewClaim", "claim"), ("AutoReviewDispatch", "enqueue")}


def _claims_a_marker(function: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    return any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and (node.func.value.id, node.func.attr) in _ARMING_PRIMITIVES
        for node in ast.walk(function)
    )


def _marker_claiming_functions() -> Iterator[tuple[str, ast.FunctionDef | ast.AsyncFunctionDef]]:
    for path, tree in src_modules():
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and _claims_a_marker(node):
                yield f"{path.relative_to(SRC_DIR)}::{node.name}", node


def test_every_loop_review_arm_asks_the_round_cap() -> None:
    uncapped = [
        name
        for name, function in _marker_claiming_functions()
        if _CAP not in _called_names(function) and name != _OWNER_ORDERED
    ]

    assert not uncapped, f"loop review arms that claim a SelfPrReviewClaim without {_CAP}: {uncapped}"


def test_the_walk_sees_the_arms_it_guards() -> None:
    arms = {name for name, _ in _marker_claiming_functions()}

    assert arms == {
        "loop/persistence_self_pr_review.py::handle_self_pr_review",
        "core/review/review_arming.py::arm_review",
        _OWNER_ORDERED,
    }

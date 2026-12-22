"""Whether a held ticket's work already reached the target, and what happens to the hold, each have one home.

``core.review.branch_shipped`` answers whether a forge branch still holds a change, and every forge read of unshipped
branches routes through it. ``loop.shipping_hold_settle`` is the only settler of a held review and the only caller
of the one card producer.
"""

import ast
from pathlib import Path

from tests.conformance._src_tree import SRC_DIR, parsed_modules

_PROOF_HOME = "core/review/branch_shipped.py"
_SETTLER = "loop/shipping_hold_settle.py"
_UNSHIPPED_READS = {"backends/github/branch_reads.py", "backends/gitlab/pr_reads.py"}
_TIP_EQUALITY = {"_tip_was_merged", "_matching_merged_head", "list_merged_merge_requests"}


def _modules(root: Path) -> dict[str, ast.Module]:
    return {str(path.relative_to(root)): tree for path, tree in parsed_modules(root)}


def _called(tree: ast.AST) -> set[str]:
    return {
        getattr(node.func, "id", getattr(node.func, "attr", ""))
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
    }


def _defined(tree: ast.AST) -> set[str]:
    return {node.name for node in ast.walk(tree) if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)}


def _callers(root: Path, name: str) -> set[str]:
    return {path for path, tree in _modules(root).items() if name in _called(tree)}


def _lists_branches(tree: ast.AST) -> bool:
    return any(
        isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and ("branches" in node.value or "refs" in node.value)
        for node in ast.walk(tree)
    )


def _unshipped_reads_without_the_proof(root: Path) -> set[str]:
    return {
        path
        for path, tree in _modules(root).items()
        if "list_unshipped_branches" in _defined(tree)
        and _lists_branches(tree)
        and "branch_shipped" not in _called(tree)
    }


def _tip_equality_proofs(root: Path) -> set[str]:
    return {path for path, tree in _modules(root).items() if (_defined(tree) | _called(tree)) & _TIP_EQUALITY}


def test_every_forge_read_of_unshipped_branches_asks_the_one_proof() -> None:
    assert _callers(SRC_DIR, "branch_shipped") == _UNSHIPPED_READS
    assert _unshipped_reads_without_the_proof(SRC_DIR) == set()
    assert "branch_shipped" in _defined(_modules(SRC_DIR)[_PROOF_HOME])


def test_no_module_judges_a_branch_by_the_merged_request_at_its_tip() -> None:
    assert _tip_equality_proofs(SRC_DIR) == set()


def test_only_the_core_settler_decides_a_held_review_and_raises_its_card() -> None:
    assert _callers(SRC_DIR, "admin_chose_to_ship") == {_SETTLER}
    assert _callers(SRC_DIR, "ask_about_overdue_holds") == {_SETTLER}


def test_each_held_review_pin_sees_a_second_definition(tmp_path: Path) -> None:
    (tmp_path / "second.py").write_text(
        "def list_unshipped_branches(client, project):\n"
        "    found = client.get(f'{project}/repository/branches')\n"
        "    return [b for b in found if not _tip_was_merged(b)]\n"
        "shipped = admin_chose_to_ship(ticket)\n"
        "ask_about_overdue_holds(now)\n",
        encoding="utf-8",
    )

    assert _unshipped_reads_without_the_proof(tmp_path) == {"second.py"}
    assert _tip_equality_proofs(tmp_path) == {"second.py"}
    assert _callers(tmp_path, "admin_chose_to_ship") == {"second.py"}
    assert _callers(tmp_path, "ask_about_overdue_holds") == {"second.py"}

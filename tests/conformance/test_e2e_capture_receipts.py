"""One receipt field and one capture-cache path connect publication to cleanup."""

import ast

from tests.conformance._src_tree import every_src_module, spelling_sites

_RECEIPTS = "teatree/core/evidence/capture_receipts.py"
_WORKTREE_ENV = "teatree/core/worktree/worktree_env.py"


def test_publication_and_cleanup_share_the_receipt_field() -> None:
    assert spelling_sites("e2e_posted_captures") == [_RECEIPTS]


def test_only_the_worktree_environment_builds_the_capture_cache_path() -> None:
    homes = {
        path
        for path, tree in every_src_module()
        for node in ast.walk(tree)
        if isinstance(node, ast.BinOp)
        and isinstance(node.op, ast.Div)
        and isinstance(node.right, ast.Constant)
        and node.right.value == "artifacts"
        and any(
            (isinstance(part, ast.Name) and part.id == "CACHE_DIRNAME")
            or (isinstance(part, ast.Constant) and part.value == ".t3-cache")
            for part in ast.walk(node.left)
        )
    }
    assert homes == {_WORKTREE_ENV}

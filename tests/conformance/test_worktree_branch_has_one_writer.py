"""A checkout's branch is renamed and recorded in one place: the ``Worktree`` model in ``core/models/worktree.py``."""

import ast
from collections.abc import Callable
from pathlib import Path

from tests.conformance._src_tree import SRC_DIR, parsed_modules

HOME = "core/models/worktree.py"
#: The regression corpus stages a renamed checkout and a stale recorded branch to check the reconcile, as a test would.
STAGES_A_STALE_RECORD = "eval/regression_corpus_predicates.py"


def _names_branch(node: ast.AST) -> bool:
    return isinstance(node, (ast.List, ast.Tuple)) and any(
        isinstance(item, ast.Constant) and item.value == "branch" for item in node.elts
    )


def _writes_branch(node: ast.AST) -> bool:
    if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
        return False
    if node.func.attr == "update":
        return any(keyword.arg == "branch" for keyword in node.keywords)
    if node.func.attr == "save":
        return any(keyword.arg == "update_fields" and _names_branch(keyword.value) for keyword in node.keywords)
    return False


def _renames_a_branch(node: ast.AST) -> bool:
    if not isinstance(node, ast.List | ast.Tuple | ast.Call):
        return False
    items = node.args if isinstance(node, ast.Call) else node.elts
    words = [item.value for item in items if isinstance(item, ast.Constant)]
    return any(a == "branch" and b in {"-m", "-M", "--move"} for a, b in zip(words, words[1:], strict=False))


def _writers(root: Path, writes: Callable[[ast.AST], bool]) -> set[str]:
    return {str(path.relative_to(root)) for path, tree in parsed_modules(root) if any(map(writes, ast.walk(tree)))}


def test_only_the_worktree_model_writes_a_recorded_branch() -> None:
    assert _writers(SRC_DIR, _writes_branch) == {HOME, STAGES_A_STALE_RECORD}


def test_only_the_worktree_model_renames_a_checkouts_branch() -> None:
    assert _writers(SRC_DIR, _renames_a_branch) == {HOME, STAGES_A_STALE_RECORD}


def test_the_scan_sees_a_second_writer(tmp_path: Path) -> None:
    (tmp_path / "by_update.py").write_text("Worktree.objects.filter(pk=1).update(branch='x')\n", encoding="utf-8")
    (tmp_path / "by_save.py").write_text("row.save(update_fields=['branch'])\n", encoding="utf-8")
    (tmp_path / "other_field.py").write_text("row.save(update_fields=['extra'])\n", encoding="utf-8")
    (tmp_path / "by_git.py").write_text("run(['git', 'branch', '-m', old, new])\n", encoding="utf-8")

    assert _writers(tmp_path, _writes_branch) == {"by_update.py", "by_save.py"}
    assert _writers(tmp_path, _renames_a_branch) == {"by_git.py"}

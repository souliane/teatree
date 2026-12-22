"""teatree removes a checkout through ``utils.git_worktree`` alone: git refuses its own lock to anybody else."""

import ast
from pathlib import Path

from tests.conformance._src_tree import python_files

REPO_ROOT = Path(__file__).resolve().parents[2]
SCANNED_ROOTS = ("src/teatree", "hooks/scripts", "scripts")
HOMES = frozenset({"src/teatree/utils/git_worktree.py"})


def _asks_git_to_remove(node: ast.AST) -> bool:
    if not isinstance(node, ast.List | ast.Tuple):
        return False
    words = [item.value if isinstance(item, ast.Constant) else None for item in node.elts]
    return any(pair == ("worktree", "remove") for pair in zip(words, words[1:], strict=False))


def _removals() -> set[str]:
    return {
        path.relative_to(REPO_ROOT).as_posix()
        for root in SCANNED_ROOTS
        for path in python_files(REPO_ROOT / root)
        if any(map(_asks_git_to_remove, ast.walk(ast.parse(path.read_text(encoding="utf-8")))))
    }


def test_only_the_worktree_home_asks_git_to_remove_a_checkout() -> None:
    assert _removals() == HOMES

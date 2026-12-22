"""Where a worktree row's git commands run has one home: ``Worktree.checkout_path``, never an inline fallback."""

import ast
from pathlib import Path

from tests.conformance._src_tree import python_files

SRC = Path(__file__).resolve().parents[2] / "src"
HOME = "teatree/core/models/worktree.py"


def _reads(node: ast.AST, name: str) -> bool:
    return any(
        (isinstance(part, ast.Attribute) and part.attr == name)
        or (isinstance(part, ast.Constant) and part.value == name)
        for part in ast.walk(node)
    )


def _inline_fallbacks(root: Path) -> set[str]:
    found = set()
    for path in python_files(root):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not (isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or)):
                continue
            recorded = next((i for i, value in enumerate(node.values) if _reads(value, "worktree_path")), None)
            if recorded is not None and any(_reads(value, "repo_path") for value in node.values[recorded + 1 :]):
                found.add(str(path.relative_to(root)))
    return found


def test_only_the_worktree_model_falls_back_from_a_recorded_worktree_to_the_repo_path() -> None:
    assert _inline_fallbacks(SRC) == {HOME}


def test_the_scan_sees_each_spelling_of_the_fallback(tmp_path: Path) -> None:
    (tmp_path / "second.py").write_text(
        "a = worktree.worktree_path or worktree.repo_path\n"
        "b = (worktree.extra or {}).get('worktree_path', '') or worktree.repo_path\n"
        "c = extra.get('worktree_path') or row.repo_path\n"
        "d = wt_path or Path(worktree.repo_path)\n",
        encoding="utf-8",
    )
    (tmp_path / "third.py").write_text("d = wt_path or Path(worktree.repo_path)\n", encoding="utf-8")

    assert _inline_fallbacks(tmp_path) == {"second.py"}

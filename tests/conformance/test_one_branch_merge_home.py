"""A git merge runs in two places, the target or a finished part into the ticket branch, through one gated write."""

import ast
from itertools import pairwise
from pathlib import Path

from tests.conformance._src_tree import SRC_DIR, src_modules

TARGET_HOME = SRC_DIR / "utils" / "target_merge.py"
PARTS_HOME = SRC_DIR / "core" / "task_parts" / "integrate.py"
GATED_WRITE = SRC_DIR / "utils" / "git_containment" / "gated_write.py"
HOMES = frozenset({TARGET_HOME, PARTS_HOME, GATED_WRITE})
FAST_FORWARD_ONLY = "--ff-only"


def _is(node: ast.expr | None, text: str) -> bool:
    return isinstance(node, ast.Constant) and node.value == text


def _is_merge_verb(node: ast.AST) -> bool:
    if isinstance(node, ast.List):
        return any(_is(item, "merge") and not _is(after, FAST_FORWARD_ONLY) for item, after in pairwise(node.elts))
    if isinstance(node, ast.Call):
        return any(
            _is(item, "merge") and _is_option(after) and not _is(after, FAST_FORWARD_ONLY)
            for item, after in pairwise(node.args)
        )
    return False


def _is_option(node: ast.expr | None) -> bool:
    return isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value.startswith("--")


def merges_outside_the_home(modules: tuple[tuple[Path, ast.Module], ...]) -> list[str]:
    return [
        f"{path.relative_to(SRC_DIR)}:{node.lineno}"
        for path, tree in modules
        if path.resolve() not in HOMES
        for node in ast.walk(tree)
        if _is_merge_verb(node)
    ]


def test_only_the_home_runs_a_git_merge() -> None:
    assert merges_outside_the_home(src_modules()) == []


def test_each_home_still_runs_a_merge() -> None:
    for home in HOMES:
        assert any(_is_merge_verb(node) for node in ast.walk(ast.parse(home.read_text(encoding="utf-8")))), home


def test_the_walk_sees_a_second_merge(tmp_path: Path) -> None:
    stray = tmp_path / "stray.py"
    stray.write_text(
        'run(args=["merge", "--no-edit", target])\n'
        'run(args=["merge", "--ff-only", head])\n'
        'run(args=["merge-base", a, b])\n'
        'spans.setdefault("merge", [])\n'
        'CriticRecorder(ticket, "merge", head_sha)\n'
        'git(path, "merge", "--no-edit", target)\n'
    )
    found = merges_outside_the_home(((SRC_DIR / "stray.py", ast.parse(stray.read_text())),))
    assert sorted(found) == ["stray.py:1", "stray.py:6"]

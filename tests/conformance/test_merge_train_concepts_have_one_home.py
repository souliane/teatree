"""A merge-train pipeline, and a project that merges through trains, are each recognised in one place."""

import ast
from pathlib import Path

from teatree.core.review.gitlab_head_pipeline import TRAIN_REF_SUFFIX
from tests.conformance._src_tree import python_files

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src" / "teatree"
HOMES = {
    "merge_trains_enabled": "backends/gitlab/merge_trains.py",
    TRAIN_REF_SUFFIX: "core/review/gitlab_head_pipeline.py",
}
PLANTED = 'def joined(project):\n    return project.get("merge_trains_enabled") is True\n'


def _spellings(tree: ast.AST) -> set[str]:
    return {node.value for node in ast.walk(tree) if isinstance(node, ast.Constant) and node.value in HOMES}


def test_the_detector_finds_a_planted_second_reader() -> None:
    assert _spellings(ast.parse(PLANTED)) == {"merge_trains_enabled"}


def test_each_spelling_lives_only_in_its_home() -> None:
    found = {
        (str(path.relative_to(SRC)), spelling)
        for path in python_files(SRC)
        for spelling in _spellings(ast.parse(path.read_text(encoding="utf-8")))
    }

    assert found == {(home, spelling) for spelling, home in HOMES.items()}

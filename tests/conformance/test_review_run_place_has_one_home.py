"""A freed run place goes to a waiting review first: those reviews are named in one place and read where places go."""

import ast
from pathlib import Path

from teatree.agent_sandbox import dispatch
from teatree.core import agent_admission, managers_admission
from tests.conformance._src_tree import resolved_modules

SRC = Path(__file__).resolve().parents[2] / "src"
HOME = Path(managers_admission.__file__).resolve()
PLACES = Path(dispatch.__file__).resolve()


def _definitions(root: Path, name: str) -> set[Path]:
    return {
        path
        for path, tree in resolved_modules(root)
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name == name
    }


def _callers(root: Path, name: str) -> set[Path]:
    return {
        path
        for path, tree in resolved_modules(root)
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and getattr(node.func, "id", getattr(node.func, "attr", "")) == name
    }


def test_the_reviews_a_freed_place_waits_for_are_defined_once_and_read_only_for_claims_and_leases() -> None:
    assert _definitions(SRC, "can_claim") == {HOME}
    assert _definitions(SRC, "_review_row_q") == {HOME}
    assert _callers(SRC, "can_claim") == {PLACES, Path(agent_admission.__file__).resolve()}


def test_the_scans_see_a_second_definition_and_a_second_reader(tmp_path: Path) -> None:
    planted = tmp_path / "planted.py"
    planted.write_text("def can_claim(task_pk, now): ...\nkept = RunPool.can_claim(1, now)\n", encoding="utf-8")

    assert _definitions(tmp_path, "can_claim") == _callers(tmp_path, "can_claim") == {planted.resolve()}

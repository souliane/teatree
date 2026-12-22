"""A loop's own turns are read from ``core.forge_url.is_loop_row_url`` alone, by the attempt-cap readers."""

import ast
from pathlib import Path

from tests.conformance._src_tree import python_files

SRC = Path(__file__).resolve().parents[2] / "src"
CAP_READERS = {"teatree/core/models/task_repair.py", "teatree/loop/transient_requeue.py"}
_RULE = "own_turns"
_OLD_NAME = "loop_turn_row"


def _asking_for_own_turns(root: Path) -> set[str]:
    return {
        str(path.relative_to(root))
        for path in python_files(root)
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Call) and any(keyword.arg == _RULE for keyword in node.keywords)
    }


def _names(node: ast.AST) -> list[str]:
    return [name for key in ("name", "attr", "id") if isinstance(name := getattr(node, key, None), str)]


def _naming_a_second_rule(root: Path) -> set[str]:
    return {
        str(path.relative_to(root))
        for path in python_files(root)
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if any(_OLD_NAME in name for name in _names(node))
    }


def test_only_the_attempt_cap_readers_ask_for_a_loops_own_turns_and_no_second_rule_exists() -> None:
    assert _asking_for_own_turns(SRC) == CAP_READERS
    assert _naming_a_second_rule(SRC) == set()


def test_the_scan_sees_a_second_rule_and_a_third_reader(tmp_path: Path) -> None:
    (tmp_path / "second.py").write_text(
        "def is_loop_turn_row(self):\n    return is_loop_row_url(self.issue_url, own_turns=True)\n", encoding="utf-8"
    )

    assert _asking_for_own_turns(tmp_path) == {"second.py"}
    assert _naming_a_second_rule(tmp_path) == {"second.py"}

"""Admission decides from measurements and quota alone: no entry point accepts a caller's seat count."""

import ast
from pathlib import Path

from tests.conformance._src_tree import SRC_DIR, parsed_modules

FIXED_COUNT_PARAMETERS = frozenset({"static_ceiling", "max_runs", "max_job_runs", "max_large_runs"})


def fixed_count_parameters(root: Path) -> set[str]:
    return {
        f"{path.relative_to(root)}:{node.name}({argument.arg})"
        for path, tree in parsed_modules(root)
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
        for argument in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs)
        if argument.arg in FIXED_COUNT_PARAMETERS
    }


def fixed_count_arguments(root: Path) -> set[str]:
    return {
        f"{path.relative_to(root)}:{node.lineno}"
        for path, tree in parsed_modules(root)
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        for keyword in node.keywords
        if keyword.arg in FIXED_COUNT_PARAMETERS
    }


def test_no_admission_entry_point_accepts_a_fixed_count() -> None:
    assert fixed_count_parameters(SRC_DIR) == set()
    assert fixed_count_arguments(SRC_DIR) == set()


def test_the_scan_finds_a_planted_fixed_count(tmp_path: Path) -> None:
    (tmp_path / "planted.py").write_text(
        "def decide(*, quota, static_ceiling=None):\n    return quota\n\n\ndecide(quota=1, static_ceiling=3)\n"
    )

    assert fixed_count_parameters(tmp_path) == {"planted.py:decide(static_ceiling)"}
    assert fixed_count_arguments(tmp_path) == {"planted.py:5"}

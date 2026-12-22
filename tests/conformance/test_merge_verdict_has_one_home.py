"""A merge needs one merge_safe verdict at its head, decided by the verdict manager and nowhere else."""

import ast
import inspect
from pathlib import Path

from teatree.core.merge.authorization import assert_review_verdict_gate
from tests.conformance._src_tree import relative_modules, walk_nodes

SRC = Path(__file__).resolve().parents[2] / "src"
RETIRED = frozenset(
    {
        "GUARD_RAIL_VERDICTS",
        "required_independent_verdicts",
        "independent_verdicts_at",
        "assert_independent_verdicts",
        "SECOND_LANE_MARKER",
        "second_lane_pr",
        "second_lane_reviewer_identity",
        "_arm_second_lane",
    }
)


def _names(node: ast.AST) -> set[str]:
    return {
        name
        for child in ast.walk(node)
        if (
            name := getattr(child, "id", None)
            or getattr(child, "attr", None)
            or getattr(child, "name", None)
            or getattr(child, "arg", None)
        )
    }


def _naming_a_retired_count(root: Path) -> set[str]:
    return {name for name, tree in relative_modules(root).items() if _names(tree) & RETIRED}


def _comparing_have_with_required(root: Path) -> set[str]:
    return {
        name
        for name, tree in relative_modules(root).items()
        for compare in walk_nodes(tree)
        if isinstance(compare, ast.Compare) and {"have", "required"} <= _names(compare)
    }


def _counting_reviewer_lanes(root: Path) -> set[str]:
    return {
        name
        for name, tree in relative_modules(root).items()
        for call in walk_nodes(tree)
        if isinstance(call, ast.Call)
        and isinstance(call.func, ast.Name)
        and call.func.id == "len"
        and any(isinstance(arg, ast.SetComp) and "reviewer_lane" in _names(arg.elt) for arg in call.args)
    }


def test_the_merge_gate_reads_the_verdict_at_the_head_and_never_the_changed_files() -> None:
    assert list(inspect.signature(assert_review_verdict_gate).parameters) == ["slug", "pr_id", "head_sha"]
    assert "effective_state_at" in inspect.getsource(assert_review_verdict_gate)


def test_no_module_names_a_verdict_count_or_a_second_reviewer_lane() -> None:
    assert _naming_a_retired_count(SRC) == set()


def test_no_module_compares_a_verdict_count_with_a_required_count() -> None:
    assert _comparing_have_with_required(SRC) == set()


def test_no_module_counts_reviewer_lanes() -> None:
    assert _counting_reviewer_lanes(SRC) == set()


def test_the_scan_sees_a_second_home(tmp_path: Path) -> None:
    (tmp_path / "planted.py").write_text(
        "GUARD_RAIL_VERDICTS = 2\n"
        "have = len({reviewer_lane(v.reviewer_identity) for v in at_head})\n"
        "blocked = facts.have < (facts.required or 0)\n",
        encoding="utf-8",
    )

    found = (
        _naming_a_retired_count(tmp_path),
        _comparing_have_with_required(tmp_path),
        _counting_reviewer_lanes(tmp_path),
    )
    assert found == ({"planted.py"}, {"planted.py"}, {"planted.py"})

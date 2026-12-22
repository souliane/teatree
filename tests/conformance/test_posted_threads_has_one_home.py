"""Every posting door asks `posted_threads` whether a point is already said, by us or a colleague, and if open."""

import ast
from pathlib import Path

import pytest

from tests._factory_owned import instance_sources
from tests.conformance._src_tree import SRC_DIR, parsed_file, parsed_modules

_HOME = SRC_DIR / "core" / "review" / "posted_threads.py"
_HELPERS = frozenset(
    {
        "closed_refusal",
        "said_text",
        "thread_carrying",
        "point_carried",
        "posted_threads",
        "point_on_the_merge_request",
        "colleague_thread_saying",
    }
)
_COLLEAGUE_RULE = frozenset({"point_on_the_merge_request", "colleague_thread_saying"})
_DOORS = (
    SRC_DIR / "core" / "review" / "nit_lane.py",
    SRC_DIR / "core" / "review" / "verdict_findings_publish.py",
    SRC_DIR / "cli" / "review" / "postable_gate.py",
)


def test_no_second_module_defines_a_posted_point_helper() -> None:
    defined_elsewhere = [
        f"{path.relative_to(SRC_DIR)}:{node.name}"
        for path, module in parsed_modules(SRC_DIR)
        if path != _HOME
        for node in ast.walk(module)
        if isinstance(node, ast.FunctionDef) and node.name in _HELPERS
    ]
    assert defined_elsewhere == []


@pytest.mark.parametrize("door", _DOORS, ids=lambda path: path.name)
def test_each_door_imports_the_checks_from_the_one_home(door: Path) -> None:
    module = dict(parsed_modules(SRC_DIR))[door]
    imported = {
        alias.name
        for node in ast.walk(module)
        if isinstance(node, ast.ImportFrom) and node.module == "teatree.core.review.posted_threads"
        for alias in node.names
    }
    assert "closed_refusal" in imported
    assert imported & {"thread_carrying", "point_on_the_merge_request"}
    assert imported & _COLLEAGUE_RULE


def test_the_review_flow_reads_a_posted_blocker_from_the_same_home() -> None:
    module = dict(parsed_modules(SRC_DIR))[SRC_DIR / "core" / "review" / "review_flow_state.py"]
    imported = {
        alias.name
        for node in ast.walk(module)
        if isinstance(node, ast.ImportFrom) and node.module == "teatree.core.review.posted_threads"
        for alias in node.names
    }
    assert "point_on_the_merge_request" in imported


def test_only_the_hand_comment_chain_lets_a_note_onto_a_merged_mr() -> None:
    modules = (*parsed_modules(SRC_DIR), *((path, parsed_file(path)) for path in instance_sources()))
    lifting = sorted(
        str(path.relative_to(SRC_DIR))
        for path, module in modules
        for node in ast.walk(module)
        if isinstance(node, ast.Call)
        for keyword in node.keywords
        if keyword.arg == "plain_note"
        and not (isinstance(keyword.value, ast.Constant) and keyword.value.value is False)
    )
    assert lifting == ["cli/review/postable_gate.py", "cli/review/pre_publish_gates.py"]

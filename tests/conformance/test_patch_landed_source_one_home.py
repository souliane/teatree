"""Whether a ref's commits are already on a target by patch is decided once, and both callers reach that one function."""

import ast
from pathlib import Path

from tests.conformance._src_tree import python_files

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SRC = _REPO_ROOT / "src"
_HOME = "patch_landed_source"
_HOME_MODULE = _SRC / "teatree/core/worktree/branch_classification.py"
_REVIEW_HEAD_MODULE = _SRC / "teatree/merge_gates/merge_request_review_head.py"
_SQUASH_LAYER = "_tree_delta_captured"


def _functions_naming(tree: ast.AST, name: str) -> list[str]:
    """The functions whose body mentions *name*, as a call or a reference."""
    return sorted(
        function.name
        for function in ast.walk(tree)
        if isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef)
        and function.name != name
        and any(
            (isinstance(node, ast.Name) and node.id == name) or (isinstance(node, ast.Attribute) and node.attr == name)
            for node in ast.walk(function)
        )
    )


def _function(path: Path, name: str) -> ast.FunctionDef:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    [found] = [node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef) and node.name == name]
    return found


def test_only_the_one_function_reads_the_squash_layer() -> None:
    readers = sorted(
        f"{path.relative_to(_SRC)}:{function}"
        for path in python_files(_SRC)
        if _SQUASH_LAYER in (text := path.read_text(encoding="utf-8"))
        for function in _functions_naming(ast.parse(text), _SQUASH_LAYER)
    )

    assert readers == [f"teatree/core/worktree/branch_classification.py:{_HOME}"]


def test_no_second_implementation_of_the_rule_exists() -> None:
    twins = sorted(
        f"{path.relative_to(_SRC)}:{node.name}"
        for path in python_files(_SRC)
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.FunctionDef) and node.name == "patches_contained"
    )

    assert twins == []


def test_the_reaper_verdict_and_the_review_head_both_call_the_one_function() -> None:
    callers = {
        "_content_redundancy": _function(_HOME_MODULE, "_content_redundancy"),
        "_contained": _function(_REVIEW_HEAD_MODULE, "_contained"),
    }

    for caller, node in callers.items():
        assert _functions_naming(ast.Module(body=[node], type_ignores=[]), _HOME) == [caller], caller


def test_a_planted_copy_of_the_squash_layer_is_seen() -> None:
    planted = ast.parse("def second(repo, ref, target):\n    return _tree_delta_captured(repo, ref, target)\n")

    assert _functions_naming(planted, _SQUASH_LAYER) == ["second"]

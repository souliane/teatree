"""The red or manual-wait verdict on an own merge request's pipeline is built in one module and decided by its scan.

Only ``MyPrsScanner`` calls ``pipeline_signal``: a CI status event wakes that scan and decides nothing, so a second
builder or a second caller would let a delivery and a scan of one pipeline decide differently.
"""

import ast

from tests.conformance._src_tree import every_src_module

_HOME = "teatree/loop/scanners/own_mr_pipeline.py"
_KINDS = frozenset({"my_pr.failed", "my_pr.manual_action"})
_KIND_NAMES = frozenset({"FAILED_KIND", "MANUAL_ACTION_KIND"})
_CALLERS = frozenset({"teatree/loop/scanners/my_prs.py"})


def _builds_a_pipeline_signal(tree: ast.Module) -> bool:
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and ast.unparse(node.func).rpartition(".")[2] == "ScanSignal"):
            continue
        for keyword in node.keywords:
            value = keyword.value
            if keyword.arg == "kind" and (
                (isinstance(value, ast.Constant) and value.value in _KINDS)
                or (isinstance(value, ast.Name) and value.id in _KIND_NAMES)
            ):
                return True
    return False


def _calls_pipeline_signal(tree: ast.Module) -> bool:
    return any(
        isinstance(node, ast.Call) and ast.unparse(node.func).rpartition(".")[2] == "pipeline_signal"
        for node in ast.walk(tree)
    )


def test_only_the_home_builds_the_pipeline_signals() -> None:
    assert [path for path, tree in every_src_module() if _builds_a_pipeline_signal(tree)] == [_HOME]


def test_only_the_scan_decides_through_the_home() -> None:
    assert {path for path, tree in every_src_module() if _calls_pipeline_signal(tree)} == _CALLERS


def test_the_pin_sees_a_second_builder() -> None:
    assert _builds_a_pipeline_signal(ast.parse('ScanSignal(kind="my_pr.failed", summary="")'))

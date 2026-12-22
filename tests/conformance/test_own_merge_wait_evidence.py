"""Both author paths report threads and required checks through the same gate."""

import ast
from pathlib import Path
from types import ModuleType

import pytest

from teatree.backends.gitlab.merge_request_approval import open_merge_request_head
from teatree.forge_client import gitlab_merge_request
from teatree.loop.scanners import own_mr_ci_facts
from teatree.merge_gates import factory_mr_facts, merge_gate_rows, own_mr_head, own_mr_merge


def _function(module: ModuleType, name: str) -> ast.FunctionDef:
    tree = ast.parse(Path(module.__file__ or "").read_text(encoding="utf-8"))
    return next(node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef) and node.name == name)


def _calls(module: ModuleType, name: str) -> set[str]:
    return {
        fn.id if isinstance(fn, ast.Name) else fn.attr
        for node in ast.walk(_function(module, name))
        if isinstance(node, ast.Call) and isinstance(fn := node.func, ast.Name | ast.Attribute)
    }


@pytest.mark.parametrize("function", ["_merge_owner_mr", "_unmet_before_merge"])
def test_author_paths_share_the_thread_and_pipeline_hold(function: str) -> None:
    called = _calls(own_mr_merge, function)
    assert "_threads_or_ci" in called
    assert called.isdisjoint({"_checks_status", "unresolved_threads"})


def test_factory_and_product_waits_use_the_same_gate_reason() -> None:
    assert "threads_row" in _calls(factory_mr_facts, "gates")
    assert {"threads_row", "wait_reason"} <= _calls(merge_gate_rows, "before_merge")
    assert "wait_reason" in _calls(own_mr_merge, "_act_on")
    assert "unresolved_threads" in _calls(merge_gate_rows, "threads_row")


def test_merge_judgement_approval_and_ci_evidence_share_the_validated_head() -> None:
    assert gitlab_merge_request.GitLabMergeRequest.open_head is open_merge_request_head
    assert "open_head" in _calls(own_mr_head, "judged_at_open_head")
    assert "open_head" in _calls(gitlab_merge_request, "approvals_for_head")
    assert "open_merge_request_head" in _calls(own_mr_ci_facts, "_read_pipeline")

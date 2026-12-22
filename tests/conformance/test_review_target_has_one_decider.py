"""One function decides a reviewing task's pull request, and one decides which merge request a new review takes."""

import ast

from tests.conformance._src_tree import every_src_module

_TARGET_HOME = "teatree/core/models/review_target.py"
_OWED_HOME = "teatree/core/models/review_checkout.py"
_OWED_RESOLVER = "pull_request_owing_review"
_TO_REVIEW_RESOLVER = "pull_request_to_review"


def _names_used(tree: ast.Module) -> set[str]:
    return {
        node.id if isinstance(node, ast.Name) else node.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Name | ast.Attribute)
    } | {alias.name for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) for alias in node.names}


def _definers(name: str) -> set[str]:
    return {
        path
        for path, tree in every_src_module()
        if any(isinstance(node, ast.FunctionDef) and node.name == name for node in ast.walk(tree))
    }


def _users(name: str) -> set[str]:
    return {path for path, tree in every_src_module() if name in _names_used(tree)}


def _spellers(literal: str) -> set[str]:
    return {
        path
        for path, tree in every_src_module()
        if any(isinstance(node, ast.Constant) and node.value == literal for node in ast.walk(tree))
    }


def test_the_review_target_of_a_task_has_one_definition() -> None:
    assert _definers("review_target_for_task") == {_TARGET_HOME}
    assert _definers("_recorded_pr_target") == {_TARGET_HOME}
    assert _users("_recorded_pr_target") == {_TARGET_HOME}


def test_the_live_pull_requests_a_review_may_target_are_read_in_one_place() -> None:
    assert _definers("review_pull_requests") == {_OWED_HOME}
    assert _users("review_pull_requests") == {
        _TARGET_HOME,
        "teatree/agents/open_mr_checkout.py",
        "teatree/core/management/commands/lifecycle.py",
        "teatree/core/review/review_skill_diff.py",
    }


def test_the_merge_request_a_new_review_takes_has_one_decider() -> None:
    assert _definers(_OWED_RESOLVER) == {_OWED_HOME}
    assert _users(_OWED_RESOLVER) == {
        "teatree/core/model_registries.py",
        "teatree/core/models/task_phase_disposition.py",
    }
    assert _spellers(_OWED_RESOLVER) == {
        "teatree/core/model_registries.py",
        "teatree/core/models/ticket.py",
        "teatree/core/models/ticket_e2e_route.py",
    }
    assert _definers(_TO_REVIEW_RESOLVER) == {_OWED_HOME}
    assert _users(_TO_REVIEW_RESOLVER) == {"teatree/core/model_registries.py"}
    assert _spellers(_TO_REVIEW_RESOLVER) == {
        "teatree/core/model_registries.py",
        "teatree/core/models/ticket_scheduling.py",
    }

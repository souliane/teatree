"""Late interruption metadata has one selector for outcome readers."""

import ast

from tests.conformance._src_tree import SRC_DIR, src_modules


def test_only_the_attempt_queryset_filters_on_late_interruption() -> None:
    readers = {
        path.relative_to(SRC_DIR).as_posix()
        for path, tree in src_modules()
        if any(
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in {"filter", "exclude"}
            and any((key.arg or "").partition("__")[0] == "late_interruption" for key in node.keywords)
            for node in ast.walk(tree)
        )
    }

    assert readers == {"core/models/task_attempt.py"}


def test_task_outcomes_and_credential_recovery_use_the_same_selector() -> None:
    consumers = {
        "core/models/task.py": {"_last_attempt_needs_user_input", "review_skipped", "recorded_by_hand"},
        "agents/credential_policy.py": {"_parked", "release_own_held_pools"},
    }
    for path, names in consumers.items():
        tree = ast.parse((SRC_DIR / path).read_text())
        passing = {
            node.name
            for node in ast.walk(tree)
            if isinstance(node, ast.FunctionDef)
            and any(
                isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute) and call.func.attr == "effective"
                for call in ast.walk(node)
            )
        }
        assert names <= passing

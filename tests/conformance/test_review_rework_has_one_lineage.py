import ast

from tests.conformance._src_tree import REPO_ROOT, src_modules


def test_dispatch_and_completion_share_the_review_rework_lineage() -> None:
    entry_point = "review_rework_lineage"
    definitions = [
        path.relative_to(REPO_ROOT).as_posix()
        for path, tree in src_modules()
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == entry_point
    ]
    callers = {
        node.name
        for _, tree in src_modules()
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef)
        and any(
            isinstance(call, ast.Call) and isinstance(call.func, ast.Name) and call.func.id == entry_point
            for call in ast.walk(node)
        )
    }

    assert definitions == ["src/teatree/core/models/task_lineage.py"]
    assert {"_handoff_payload", "advance_coded_ticket", "review_rework_tasks"} <= callers

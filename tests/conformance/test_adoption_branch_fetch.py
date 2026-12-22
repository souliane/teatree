"""Both checkout adoption commands, and the read ahead of an adoption window, reach the same live branch read."""

import ast
from pathlib import Path


def test_adoption_fetches_the_remote_branch_in_its_shared_checkout_check() -> None:
    core = Path(__file__).resolve().parents[2] / "src/teatree/core"
    files = (
        "provision/worktree_adopt.py",
        "management/commands/_workspace/ticket_intake.py",
        "management/commands/_worktree_adopt_command.py",
    )
    checks = set()
    callers = set()
    refreshers = set()
    shared = set()
    for name in files:
        module = ast.parse((core / name).read_text(encoding="utf-8"))
        for function in (node for node in ast.walk(module) if isinstance(node, ast.FunctionDef)):
            calls = {ast.unparse(node.func).split(".")[-1] for node in ast.walk(function) if isinstance(node, ast.Call)}
            if "assert_ticket_checkout" in calls:
                checks.add((name, function.name))
            if calls & {"fetch_branch", "remote_heads"}:
                callers.add((name, function.name))
            if "_refresh_branch" in calls:
                refreshers.add((name, function.name))
            if "_checked_checkout" in calls:
                shared.add((name, function.name))
    assert callers == {("provision/worktree_adopt.py", "_refresh_branch")}
    assert refreshers == {("provision/worktree_adopt.py", "assert_ticket_checkout")}
    assert checks == {
        ("provision/worktree_adopt.py", "_checked_checkout"),
        ("management/commands/_workspace/ticket_intake.py", "resolve_adopt_context"),
    }
    assert shared == {
        ("provision/worktree_adopt.py", "adopt_worktree_for_ticket"),
        ("provision/worktree_adopt.py", "read_adoption_git"),
    }

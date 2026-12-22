"""Which pull request states are settled is ``PullRequest.SETTLED_STATES``; the older copies listed here may only go."""

import ast

from tests.conformance._src_tree import SRC_DIR, src_modules

_HOME = "core/models/pull_request.py"
_OLDER_COPIES = frozenset(
    {
        "core/gates/merge_critic_arm.py",
        "core/gates/open_pr_teardown_gate.py",
        "core/gates/pr_budget_gate.py",
        "core/handover.py",
        "core/management/commands/_critic_record_commands.py",
        "core/models/ticket_worktree_checks.py",
        "core/review/stale_tasks.py",
        "loop/pr_sweep_skip_surface.py",
        "loop/scanners/override_lift.py",
        "loop/slack_answer/simple_answer.py",
        "scorecard/scanner.py",
    }
)


def _is_a_pull_request_state(node: ast.expr) -> bool:
    if not isinstance(node, ast.Attribute):
        return False
    owner = node.value
    return (isinstance(owner, ast.Attribute) and owner.attr == "State") or (
        isinstance(owner, ast.Name) and owner.id == "State"
    )


def _lists_the_settled_states(tree: ast.Module) -> bool:
    pairs = (
        node for node in ast.walk(tree) if isinstance(node, ast.Tuple | ast.List | ast.Set) and len(node.elts) == 2
    )
    return any(
        all(_is_a_pull_request_state(item) for item in pair.elts)
        and {item.attr for item in pair.elts if isinstance(item, ast.Attribute)} == {"MERGED", "CLOSED"}
        for pair in pairs
    )


def test_no_module_beyond_the_home_and_the_older_copies_lists_them() -> None:
    sites = {path.relative_to(SRC_DIR).as_posix() for path, tree in src_modules() if _lists_the_settled_states(tree)}

    assert sites - {_HOME} <= _OLDER_COPIES
    assert _HOME in sites


def test_a_planted_copy_is_seen() -> None:
    assert _lists_the_settled_states(ast.parse("X = (PullRequest.State.MERGED, PullRequest.State.CLOSED)"))
    assert not _lists_the_settled_states(ast.parse("X = (PrOpenState.MERGED, PrOpenState.CLOSED)"))

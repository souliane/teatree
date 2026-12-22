"""A reaction decides through the one function its poller calls, for a delivery and for a poll alike.

A second settler, a second signal builder or a reaction that moves state itself would let a delivery and a poll of one
change decide differently.
"""

import ast

from tests.conformance._src_tree import every_src_module, walk_nodes

_REACTIONS = "teatree/loop/scanners/event_reactions/"
_SETTLE_HOME = "teatree/loop/scanners/board_reconcile.py"
_PR_FACTS_HOME = "teatree/loop/scanners/board_reconcile_pr_facts.py"
_SIGNAL_HOME = "teatree/loop/scanners/board_reconcile_report.py"
_APPROVAL_HOME = "teatree/loop/scanners/pr_approvals.py"
_HAND_MERGE_RECORD = "teatree/core/management/commands/_hand_merge_record_commands.py"
_MERGED_CHECKOUT = "teatree/started_tickets/drain.py"
_TRANSITIONS = frozenset(
    {
        "mark_merged",
        "mark_closed",
        "reconcile_merged",
        "ignore",
        "settle_forge_state",
        "approve",
        "lose_approval",
        "request_review",
        "record_review_request",
    }
)


def _callees(tree: ast.Module) -> set[str]:
    return {ast.unparse(node.func).rpartition(".")[2] for node in walk_nodes(tree) if isinstance(node, ast.Call)}


def _callers_of(name: str) -> set[str]:
    return {path for path, tree in every_src_module() if name in _callees(tree)}


def _builds_the_board_signal(tree: ast.Module) -> bool:
    for node in walk_nodes(tree):
        if not (isinstance(node, ast.Call) and ast.unparse(node.func).rpartition(".")[2] == "ScanSignal"):
            continue
        if any(
            keyword.arg == "kind"
            and isinstance(keyword.value, ast.Constant)
            and keyword.value.value == "board.reconciled"
            for keyword in node.keywords
        ):
            return True
    return False


def test_the_poll_and_the_event_both_settle_through_the_boards_rules() -> None:
    assert _callers_of("_merged_pr_row_transitions") == {_SETTLE_HOME}
    assert _callers_of("settle_merged_or_closed") == {f"{_REACTIONS}lifecycle.py", _HAND_MERGE_RECORD, _MERGED_CHECKOUT}


def test_only_the_report_builds_the_board_signal() -> None:
    assert [path for path, tree in every_src_module() if _builds_the_board_signal(tree)] == [_SIGNAL_HOME]


def test_only_the_approval_poll_reads_the_forge_approvals_into_a_row() -> None:
    assert _callers_of("sync_forge_approvals") == {_APPROVAL_HOME}


def test_the_approval_event_decides_through_the_polls_settle() -> None:
    assert {path for path in _callers_of("settle") if path.startswith(_REACTIONS)} == {f"{_REACTIONS}review_request.py"}


def test_only_the_lifecycle_reaction_and_the_fact_stage_settle_pull_request_rows() -> None:
    scanners = "teatree/loop/scanners/"
    settlers = _callers_of("reconcile_forge_states") | _callers_of("settle_forge_state")

    assert {path for path in settlers if path.startswith(scanners)} == {
        f"{_REACTIONS}lifecycle.py",
        _PR_FACTS_HOME,
    }


def _calls_in(tree: ast.Module, class_name: str, method: str) -> set[str]:
    for node in walk_nodes(tree):
        if isinstance(node, ast.ClassDef) and node.name == class_name:
            for item in node.body:
                if isinstance(item, ast.FunctionDef) and item.name == method:
                    return {
                        ast.unparse(call.func).rpartition(".")[2]
                        for call in ast.walk(item)
                        if isinstance(call, ast.Call)
                    }
    return set()


def test_the_conflict_judge_decides_only_after_the_forges_own_ownership_read() -> None:
    modules = dict(every_src_module())
    judge_calls = _calls_in(modules["teatree/loop/scanners/mr_conflict.py"], "MrConflictJudge", "judge")

    assert {"ours_to_decide", "_signal"} <= judge_calls
    assert _callers_of("ours_to_decide") == {"teatree/loop/scanners/mr_conflict.py"}


def test_no_reaction_builds_a_signal_itself_so_each_one_comes_from_a_judge() -> None:
    building = [
        path for path, tree in every_src_module() if path.startswith(_REACTIONS) and "ScanSignal" in _callees(tree)
    ]

    assert building == []


def _imports_the_replay(tree: ast.Module) -> bool:
    return any(
        isinstance(node, ast.ImportFrom) and node.module == "teatree.loop.scanners.gitlab_replay"
        for node in walk_nodes(tree)
    )


def test_only_the_housekeeping_wiring_and_the_catch_up_verb_import_the_replay_driver() -> None:
    importing = {path for path, tree in every_src_module() if _imports_the_replay(tree)}

    assert importing == {
        "teatree/ops/management/commands/events.py",
        "teatree/loop/domain_optional_scanner_jobs.py",
    }


def test_a_reaction_moves_no_state_itself() -> None:
    moving = {
        path: sorted(_callees(tree) & _TRANSITIONS)
        for path, tree in every_src_module()
        if path.startswith(_REACTIONS) and _callees(tree) & _TRANSITIONS
    }

    assert moving == {}


def test_the_pin_sees_a_second_signal_builder() -> None:
    assert _builds_the_board_signal(ast.parse('ScanSignal(kind="board.reconciled", summary="")'))


def test_the_pin_sees_a_reaction_that_moves_state() -> None:
    assert _callees(ast.parse("row.mark_merged()")) & _TRANSITIONS

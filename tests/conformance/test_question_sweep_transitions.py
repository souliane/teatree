"""The sweep counts a dismissal or escalation through its canonical model transition."""

import ast
from collections import Counter

from tests.conformance._src_tree import REPO_ROOT, SRC_DIR, parsed_file, parsed_modules


def test_the_sweep_consumes_each_model_transition_in_one_place() -> None:
    tree = parsed_file(REPO_ROOT / "src/teatree/loop/question_drain.py")
    sweep = next(
        node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "drain_pending_questions"
    )
    writes = {"mark_stale", "mark_escalated"}
    calls = [
        node
        for node in ast.walk(sweep)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in writes
    ]
    assert Counter(call.func.attr for call in calls) == dict.fromkeys(writes, 1)
    assert not any(isinstance(node, ast.Expr) and node.value in calls for node in ast.walk(sweep))


def test_the_sender_and_the_sweep_share_the_pending_card_fold() -> None:
    for module, entry in (
        ("core/question_heal", "withdraw_healed"),
        ("loop/question_drain", "drain_pending_questions"),
    ):
        tree = parsed_file(REPO_ROOT / f"src/teatree/{module}.py")
        function = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == entry)
        names = {ast.unparse(call.func) for call in ast.walk(function) if isinstance(call, ast.Call)}
        assert "fold_pending_cards" in names


def _calls_in(module: str, function: str) -> set[str]:
    tree = parsed_file(REPO_ROOT / f"src/teatree/{module}.py")
    entry = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == function)
    return {ast.unparse(call.func) for call in ast.walk(entry) if isinstance(call, ast.Call)}


def test_folding_and_repeat_answer_reuse_share_the_decision_identity() -> None:
    assert "decision_identity" in _calls_in("core/question_heal", "_fold_key")
    assert "decision_identity" in _calls_in("core/models/question_repeat", "_same_card")


def test_waiver_retirement_and_application_share_the_binding() -> None:
    assert "bound_waiver" in _calls_in("core/question_heal", "obsolete_waivers")
    assert "bound_waiver" in _calls_in("started_tickets/e2e_waiver", "apply_answer_row")


def test_waiver_retirement_and_recording_share_the_head_check() -> None:
    assert "read_waiver_head" in _calls_in("core/question_heal", "obsolete_waivers")
    assert "read_waiver_head" in _calls_in("core/gates/e2e_waiver", "record_e2e_waiver")
    assert "read_waiver_head" in _calls_in("core/gates/e2e_waiver", "take_owner_e2e_waiver")
    complete_reads = {
        path.relative_to(SRC_DIR).as_posix()
        for path, tree in parsed_modules(SRC_DIR)
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and ast.unparse(node.func).endswith("e2e_bypass_heads")
        and any(keyword.arg == "require_complete" for keyword in node.keywords)
    }
    assert complete_reads == {"core/gates/e2e_waiver.py"}


def test_the_sender_and_the_sweep_share_answer_coordination() -> None:
    assert "try_coordinate" in _calls_in("core/answering/question_coordinator", "coordinate_pending")
    assert "try_coordinate" in _calls_in("loop/question_drain", "drain_pending_questions")


def test_folding_and_pull_request_retirement_share_the_ticket_resolver() -> None:
    assert "single_question_ticket_id" in _calls_in("core/question_heal", "_fold_key")
    assert "single_question_ticket_id" in _calls_in("loop/question_drain", "_settled_pr_subjects")

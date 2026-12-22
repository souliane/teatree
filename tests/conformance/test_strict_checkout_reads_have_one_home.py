import ast
from collections.abc import Iterator

from tests.conformance._src_tree import every_src_module

_READERS = {"teatree/core/models/ticket_checkouts.py", "teatree/core/models/ticket_worktree_checks.py"}
_STRICT_READS = {"checkout_heads", "checkout_reads", "collect_dirty_worktree_paths", "read_git_before_completing"}
_REFUSING_GATES = {"check_e2e_before_review", "check_local_e2e_dod"}
#: A warm-up only fills what a later read answers, and a task key proves nothing from an unread checkout.
_LENIENT_CALLERS = {
    ("teatree/core/models/ticket_e2e_route.py", "_leniently"),
    ("teatree/core/models/task_input_key.py", "input_key"),
}
#: Each holds its transition and retries it when a checkout cannot be read; every other reader skips that checkout.
_STRICT_CALLERS = {
    ("teatree/agents/attempt_recorder.py", "_check_before_recording"),
    ("teatree/agents/landing_verification.py", "e2e_spec_unexecuted_error"),
    ("teatree/core/gates/dod_gate.py", "_refusing_unread_checkouts"),
    ("teatree/core/managers_task_sweeps.py", "_replay"),
    ("teatree/core/models/git_outside_the_lock.py", "settle_reading_git_first"),
    ("teatree/core/models/task.py", "complete"),
    ("teatree/core/models/task.py", "complete_surfacing_advance_failure"),
    ("teatree/core/models/ticket_scheduling.py", "_refuse_if_worktree_dirty"),
    ("teatree/core/review/critic_rubric.py", "done_not_done"),
}


def _calls() -> Iterator[tuple[str, str, ast.Call]]:
    for path, tree in every_src_module():
        for function in ast.walk(tree):
            if isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef):
                for node in ast.walk(function):
                    if isinstance(node, ast.Call):
                        yield path, function.name, node


def _name(call: ast.Call) -> str:
    func = call.func
    return func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else ""


def _strict(call: ast.Call) -> bool:
    return _name(call) in _STRICT_READS and any(
        keyword.arg == "strict" and isinstance(keyword.value, ast.Constant) and keyword.value.value is True
        for keyword in call.keywords
    )


def test_only_a_transition_that_holds_and_retries_reads_checkouts_strictly() -> None:
    assert {(path, function) for path, function, call in _calls() if _strict(call)} == _STRICT_CALLERS


def test_only_the_checkout_readers_decide_whether_an_unread_checkout_is_skipped() -> None:
    assert {path for path, _function, call in _calls() if _name(call) == "skip_unread_checkout"} == _READERS


def test_only_a_warm_up_and_a_task_key_read_leniently_inside_a_strict_block() -> None:
    assert {(path, function) for path, function, call in _calls() if _name(call) == "lenient_checkout_reads"} == (
        _LENIENT_CALLERS
    )


def test_each_e2e_gate_refuses_a_checkout_it_cannot_read() -> None:
    entering = {function for path, function, call in _calls() if _name(call) == "_refusing_unread_checkouts"}

    assert entering == _REFUSING_GATES

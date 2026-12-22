"""Every caller of the Slack-answer cycle asks the one admission home before running it."""

import ast

from tests.conformance._src_tree import REPO_ROOT, python_files

_CYCLE = "run_slack_answer_cycle"
_GATE = "slack_answer_admitted"
_KNOWN_CALLERS = frozenset(
    {
        "src/teatree/loops/timer_reconciler.py::_run_slack_answer_cycle_under_lease",
        "src/teatree/core/management/commands/loop_slack_answer.py::handle",
    }
)

type Callers = dict[str, bool]


def _call_lines(node: ast.AST, name: str) -> list[int]:
    return [
        call.lineno
        for call in ast.walk(node)
        if isinstance(call, ast.Call)
        and (
            (isinstance(call.func, ast.Name) and call.func.id == name)
            or (isinstance(call.func, ast.Attribute) and call.func.attr == name)
        )
    ]


def _cycle_callers(label: str, tree: ast.AST) -> Callers:
    callers: Callers = {}
    functions = [node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)]
    inner = {id(child) for fn in functions for child in ast.walk(fn) if child is not fn}
    for fn in (fn for fn in functions if id(fn) not in inner):
        if cycle_lines := _call_lines(fn, _CYCLE):
            callers[f"{label}::{fn.name}"] = any(line < min(cycle_lines) for line in _call_lines(fn, _GATE))
    in_functions = {line for fn in functions for line in _call_lines(fn, _CYCLE)}
    if set(_call_lines(tree, _CYCLE)) - in_functions:
        callers[f"{label}::<module>"] = False
    return callers


def _src_cycle_callers() -> Callers:
    callers: Callers = {}
    for path in python_files(REPO_ROOT / "src"):
        callers |= _cycle_callers(path.relative_to(REPO_ROOT).as_posix(), ast.parse(path.read_text(encoding="utf-8")))
    return callers


def test_every_slack_answer_cycle_caller_asks_the_admission_home_first() -> None:
    callers = _src_cycle_callers()

    assert set(callers) >= _KNOWN_CALLERS
    assert [caller for caller, gated in callers.items() if not gated] == []


def test_an_ungated_timer_job_is_refused() -> None:
    planted = ast.parse(
        "@task\ndef new_answer_job():\n    run_slack_answer_cycle()\n\n"
        "def late_gate():\n    run_slack_answer_cycle()\n    slack_answer_admitted()\n"
    )

    assert _cycle_callers("planted.py", planted) == {
        "planted.py::new_answer_job": False,
        "planted.py::late_gate": False,
    }

"""A coordinator task starts in one place: ``coordinator_route.start_coordinator_task``, for the fork and its core."""

import ast
import inspect
import textwrap
from pathlib import Path

import pytest

from teatree.core.modelkit.phases import COORDINATING_PHASE
from teatree.loop.slack_answer import coordinator_route
from tests._coordinating_phase_kit import names_the_coordinating_phase
from tests.conformance._src_tree import python_files

REPO = Path(__file__).resolve().parents[2]
ROOTS = (REPO / "src",)
_HOME_SOURCE, _HOME_FIRST = inspect.getsourcelines(coordinator_route.start_coordinator_task)
HOME = (Path(coordinator_route.__file__).resolve(), range(_HOME_FIRST, _HOME_FIRST + len(_HOME_SOURCE)))


def _names_another_phase(value: ast.expr) -> bool:
    return isinstance(value, ast.Constant) and not names_the_coordinating_phase(value)


def _starts_a_coordinator(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    called = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
    return called == "dispatch_work" and any(
        keyword.arg is None or (keyword.arg == "phase" and not _names_another_phase(keyword.value))
        for keyword in node.keywords
    )


def _coordinator_starts(tree: ast.AST) -> int:
    return sum(_starts_a_coordinator(node) for node in ast.walk(tree))


def _starts_outside_the_home(roots: tuple[Path, ...], home: tuple[Path, range] = HOME) -> list[str]:
    found = []
    for root in roots:
        for path in python_files(root):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if not _starts_a_coordinator(node):
                    continue
                if path.resolve() != home[0] or node.lineno not in home[1]:
                    found.append(f"{path.name}:{node.lineno}")
    return found


def test_no_module_but_the_home_starts_a_coordinator_task() -> None:
    assert _starts_outside_the_home(ROOTS) == []


@pytest.mark.parametrize(
    "phase",
    ["COORDINATING_PHASE", "phases.COORDINATING_PHASE", f'"{COORDINATING_PHASE}"', "phase", "**spread"],
    ids=["the-name", "an-attribute", "the-literal", "a-variable", "a-spread"],
)
def test_the_scan_sees_a_second_start_however_the_phase_is_spelled(tmp_path: Path, phase: str) -> None:
    argument = phase if phase.startswith("**") else f"phase={phase}"
    (tmp_path / "planted.py").write_text(f"dispatch_work(origin=o, {argument})\n", encoding="utf-8")

    assert _starts_outside_the_home((tmp_path,)) == ["planted.py:1"]


@pytest.mark.parametrize("argument", ["", 'phase="debugging"'], ids=["the-default", "another-literal-phase"])
def test_the_scan_lets_a_dispatch_of_another_phase_through(tmp_path: Path, argument: str) -> None:
    (tmp_path / "planted.py").write_text(f"dispatch_work(origin=o, {argument})\n", encoding="utf-8")

    assert _starts_outside_the_home((tmp_path,)) == []


def test_the_home_file_excuses_only_the_home_function(tmp_path: Path) -> None:
    planted = tmp_path / "planted.py"
    planted.write_text(
        "def start_coordinator_task(origin):\n    dispatch_work(origin=origin, phase=COORDINATING_PHASE)\n\n\n"
        "def g(origin):\n    dispatch_work(origin=origin, phase=COORDINATING_PHASE)\n",
        encoding="utf-8",
    )

    assert _starts_outside_the_home((tmp_path,), home=(planted.resolve(), range(1, 3))) == ["planted.py:6"]


def test_the_home_function_starts_exactly_one_coordinator() -> None:
    assert HOME[0] == (REPO / "src/teatree/loop/slack_answer/coordinator_route.py").resolve()
    assert _coordinator_starts(ast.parse(textwrap.dedent("".join(_HOME_SOURCE)))) == 1


def test_the_count_sees_a_second_start_inside_the_home_function() -> None:
    planted = (
        "def start_coordinator_task(origin):\n"
        "    dispatch_work(origin=origin, phase=COORDINATING_PHASE)\n"
        "    dispatch_work(origin=origin, phase=COORDINATING_PHASE)\n"
    )

    assert _coordinator_starts(ast.parse(planted)) == 2


def _scoped_calls(function: object, names: set[str]) -> dict[str, int]:
    tree = ast.parse(textwrap.dedent(inspect.getsource(function)))
    calls = [call for call in ast.walk(tree) if isinstance(call, ast.Call) and getattr(call.func, "id", "") in names]
    return {call.func.id: len(call.args) + len(call.keywords) for call in calls}


def test_the_wait_rule_waits_only_on_its_own_thread_and_retires_nothing() -> None:
    arity = _scoped_calls(
        coordinator_route.must_wait_for_the_session, {"colleague_session_active", "retire_unstarted_coordinators"}
    )

    assert arity == {"colleague_session_active": 3}


def test_the_retirement_that_precedes_the_wait_rule_has_the_channel_scope() -> None:
    arity = _scoped_calls(coordinator_route.retire_what_cannot_take_the_message, {"retire_unstarted_coordinators"})

    assert arity == {"retire_unstarted_coordinators": 4}
    tree = ast.parse(textwrap.dedent(inspect.getsource(coordinator_route.retire_what_cannot_take_the_message)))
    [retire] = [
        call
        for call in ast.walk(tree)
        if isinstance(call, ast.Call) and getattr(call.func, "id", "") == "retire_unstarted_coordinators"
    ]
    assert ast.unparse(retire.args[-1]) == "unit.lead.thread_ts"


def test_the_stop_halts_with_the_same_channel_scope_the_wait_uses() -> None:
    stop = ast.parse(textwrap.dedent(inspect.getsource(coordinator_route._stop)))
    halts = [
        call
        for call in ast.walk(stop)
        if isinstance(call, ast.Call) and getattr(call.func, "id", "") == "halt_coordinators"
    ]

    assert [len(call.args) + len(call.keywords) for call in halts] == [2]

"""Whether an open session takes a message, or closes for a task that waits, is decided in one place: ``IdlePolicy``."""

import ast
from pathlib import Path

import pytest

from teatree.agents import live_idle
from teatree.agents.live_idle import STANDARD_IDLE_POLICY, Arrival, idle_policy_for
from tests.conformance._src_tree import relative_modules

SRC = Path(__file__).resolve().parents[2] / "src"
HOME = Path(live_idle.__file__).resolve()
_DECISION_NAMES = frozenset({"Arrival", "takes", "closes_for_a_waiting_task", "yields_when_idle"})
_ASKERS = {
    "Arrival": {"teatree/loop/slack_answer/coordinator_route.py"},
    "takes": {"teatree/loop/slack_answer/coordinator_route.py"},
    "closes_for_a_waiting_task": {"teatree/agents/runner_heartbeat.py"},
    "another_coordinator_waits": {"teatree/agents/heartbeat_reads.py"},
}
COORDINATING = idle_policy_for("coordinating")
RESIDENT = idle_policy_for("coordinating", resident=True)


def _defined(node: ast.AST) -> str | None:
    if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
        return node.name
    if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
        return node.id
    if isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Store):
        return node.attr
    if isinstance(node, ast.keyword | ast.arg):
        return node.arg
    return None


def _trees(root: Path, home: Path) -> list[tuple[str, ast.Module]]:
    return [
        (relative, tree) for relative, tree in relative_modules(root).items() if (root / relative).resolve() != home
    ]


def _second_definitions(root: Path, home: Path = HOME) -> list[str]:
    return [
        f"{path}:{getattr(node, 'lineno', 0)}: {name}"
        for path, tree in _trees(root, home)
        for node in ast.walk(tree)
        if (name := _defined(node)) in _DECISION_NAMES
    ]


def _read(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
        return node.id
    if isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load):
        return node.attr
    return None


def _askers(root: Path, name: str, home: Path = HOME) -> set[str]:
    return {path for path, tree in _trees(root, home) for node in ast.walk(tree) if _read(node) == name}


def test_no_other_module_decides_the_yield() -> None:
    assert _second_definitions(SRC) == []


@pytest.mark.parametrize(("name", "askers"), sorted(_ASKERS.items()))
def test_only_the_route_and_the_heartbeat_ask_the_policy(name: str, askers: set[str]) -> None:
    assert _askers(SRC, name) == askers


@pytest.mark.parametrize(
    "source",
    [
        "def takes(arrival, idle): ...",
        "def closes_for_a_waiting_task(idle, waits): ...",
        "class Arrival: ...",
        "policy = IdlePolicy(window_seconds=None, yields_when_idle=True)",
        "yields_when_idle = True",
    ],
)
def test_the_scan_sees_a_second_module_deciding_the_yield(tmp_path: Path, source: str) -> None:
    (tmp_path / "planted.py").write_text(source + "\n", encoding="utf-8")

    assert len(_second_definitions(tmp_path)) == 1


def test_the_scan_sees_a_second_asker(tmp_path: Path) -> None:
    (tmp_path / "planted.py").write_text("policy.takes(arrival, idle=True)\n", encoding="utf-8")

    assert _askers(tmp_path, "takes") == {"planted.py"}


@pytest.mark.parametrize(
    ("in_its_thread", "idle", "taken"),
    [(True, True, True), (True, False, True), (False, True, True), (False, False, False)],
)
def test_a_coordinating_session_takes_its_thread_always_and_the_rest_of_its_conversation_when_idle(
    *, in_its_thread: bool, idle: bool, taken: bool
) -> None:
    arrival = Arrival(in_its_thread=in_its_thread, same_asker_level=True, same_sender=True)

    assert COORDINATING.takes(arrival, idle=idle) is taken


@pytest.mark.parametrize("idle", [True, False])
def test_an_idle_session_takes_a_message_from_another_thread_only_from_its_own_sender(*, idle: bool) -> None:
    assert not COORDINATING.takes(Arrival(in_its_thread=False, same_asker_level=True, same_sender=False), idle=idle)
    assert COORDINATING.takes(Arrival(in_its_thread=True, same_asker_level=True, same_sender=False), idle=idle)


@pytest.mark.parametrize("in_its_thread", [True, False])
@pytest.mark.parametrize("idle", [True, False])
def test_a_message_of_another_asker_level_is_never_taken(*, in_its_thread: bool, idle: bool) -> None:
    arrival = Arrival(in_its_thread=in_its_thread, same_asker_level=False, same_sender=True)

    assert not COORDINATING.takes(arrival, idle=idle)
    assert not STANDARD_IDLE_POLICY.takes(arrival, idle=idle)


@pytest.mark.parametrize("same_sender", [True, False])
def test_the_resident_coordinator_takes_any_admin_thread_idle_or_busy(*, same_sender: bool) -> None:
    elsewhere = Arrival(in_its_thread=False, same_asker_level=True, same_sender=same_sender)
    here = Arrival(in_its_thread=True, same_asker_level=True, same_sender=same_sender)

    assert RESIDENT.takes(elsewhere, idle=True)
    assert RESIDENT.takes(elsewhere, idle=False)
    assert RESIDENT.takes(here, idle=False)
    assert not RESIDENT.takes(Arrival(in_its_thread=True, same_asker_level=False, same_sender=True), idle=True)


def test_the_resident_coordinator_has_no_idle_window_and_still_yields() -> None:
    assert RESIDENT.window_seconds is None
    assert RESIDENT.closes_for_a_waiting_task(idle=True, another_waits=lambda: True)


def test_a_session_of_another_phase_takes_only_its_own_thread() -> None:
    assert STANDARD_IDLE_POLICY.takes(Arrival(in_its_thread=True, same_asker_level=True, same_sender=True), idle=True)
    assert not STANDARD_IDLE_POLICY.takes(
        Arrival(in_its_thread=False, same_asker_level=True, same_sender=True), idle=True
    )


def test_an_idle_coordinating_session_closes_for_a_waiting_task_and_a_busy_one_finishes_its_turn() -> None:
    assert COORDINATING.closes_for_a_waiting_task(idle=True, another_waits=lambda: True)
    assert not COORDINATING.closes_for_a_waiting_task(idle=True, another_waits=lambda: False)
    assert not COORDINATING.closes_for_a_waiting_task(idle=False, another_waits=lambda: True)


def test_a_session_of_another_phase_never_closes_for_a_waiting_task_and_does_not_ask() -> None:
    def never_asked() -> bool:
        raise AssertionError

    assert not STANDARD_IDLE_POLICY.closes_for_a_waiting_task(idle=True, another_waits=never_asked)

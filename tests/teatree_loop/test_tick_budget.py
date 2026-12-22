"""teatree.loop.tick_budget — the one work budget a deadlined tick's passes clip to."""

import ast
import math
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from django.test import TestCase

from teatree.core.cleanup.artifact_eviction import ArtifactEvictionPlan
from teatree.core.models.resource_pressure_marker import ResourcePressureMarker
from teatree.loop import mechanical_artifacts, tick_budget
from teatree.loop.job_identity import _ScannerJob
from teatree.loop.phases.scan import scan_phase
from teatree.loop.scanners.base import ScanSignal
from teatree.loops import deadlined_tick

SRC = Path(__file__).resolve().parents[2] / "src"


@pytest.fixture
def spent_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(tick_budget.TICK_BUDGET_ENV, f"{time.time() - 1:.3f}")


def test_outside_a_deadlined_tick_nothing_is_clipped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(tick_budget.TICK_BUDGET_ENV, raising=False)
    assert tick_budget.remaining_tick_seconds() is None
    assert tick_budget.pass_budget_seconds(None, ceiling=60.0) == pytest.approx(60.0)
    assert tick_budget.pass_budget_seconds(5, ceiling=60.0) == pytest.approx(5.0)


def test_a_pass_gets_what_is_left_of_the_tick_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    # Cut to the millisecond, never rounded up: a rounded value can lie past "now + 20" and read as more than 20 left.
    until = math.floor((time.time() + 20) * 1000) / 1000
    monkeypatch.setenv(tick_budget.TICK_BUDGET_ENV, f"{until:.3f}")
    assert 0 < tick_budget.pass_budget_seconds(None, ceiling=60.0) <= 20


def test_the_worker_hands_every_tick_a_budget_inside_its_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    before = time.time()
    until = float(deadlined_tick.tick_subprocess_env(300.0)[tick_budget.TICK_BUDGET_ENV])
    assert before + 200 <= until < before + 300


class _SlowScanner:
    name = "slow"

    def __init__(self) -> None:
        self.released = threading.Event()

    def scan(self) -> list[ScanSignal]:
        self.released.wait(5)
        return []


@pytest.mark.usefixtures("spent_budget")
def test_a_scan_out_of_tick_budget_returns_without_waiting_for_its_own_deadline() -> None:
    slow = _SlowScanner()
    started = time.monotonic()
    outcome = scan_phase([_ScannerJob(scanner=slow, overlay="")])
    waited = time.monotonic() - started
    slow.released.set()
    assert waited < 3
    assert "timed out" in outcome.errors["slow"]


class OutOfBudgetResourcePressureTests(TestCase):
    @pytest.mark.usefixtures("spent_budget")
    def test_the_artifact_pass_defers_its_steps_and_returns_a_partial_plan(self) -> None:
        from unittest.mock import patch

        with patch.object(
            mechanical_artifacts, "plan_artifact_eviction", return_value=ArtifactEvictionPlan(refusal="control")
        ):
            mechanical_artifacts.sweep_artifacts({})

        plan = ResourcePressureMarker.load().last_artifact_plan
        assert "DEFER idle database copies — pass budget exhausted" in plan
        assert "DEFER orphan env dirs — pass budget exhausted" in plan


def _names(tree: ast.Module) -> set[str]:
    return {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)} | {
        node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)
    }


def test_the_tick_budget_is_read_in_one_module_and_every_pass_budget_goes_through_it() -> None:
    home = SRC / "teatree" / "loop" / "tick_budget.py"
    readers, bypasses = [], []
    for path in sorted(SRC.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        if path != home and "TICK_BUDGET_ENV" in _names(ast.parse(text)):
            readers.append(path.name)
        bypasses.extend(
            f"{path.name}: {line.strip()}"
            for line in text.splitlines()
            if 'get("budget_seconds")' in line and "pass_budget_seconds(" not in line
        )
    assert readers == []
    assert bypasses == []
    assert _pass_helper_homes() == {"tick_budget.py"}
    assert _recovery_steps_outside_a_bounded_pass() == []
    assert _started_ticket_walks_without_a_budget_check() == []


_PASS_HELPERS = frozenset({"bounded_pass", "pass_spent"})
_STARTED_TICKET_WALKS = {
    "started_tickets/sweep.py": ("_close_cards_of_finished_tickets", "_classify_untouched", "sweep"),
    "started_tickets/settle.py": ("run",),
    "loop/reply_replay.py": ("replay_card_replies",),
}


def _pass_helper_homes() -> set[str]:
    return {
        path.name
        for path in SRC.rglob("*.py")
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.FunctionDef) and node.name in _PASS_HELPERS
    }


def _calls(node: ast.AST, name: str) -> bool:
    return any(
        isinstance(call, ast.Call) and name in {getattr(call.func, "id", ""), getattr(call.func, "attr", "")}
        for call in ast.walk(node)
    )


def _recovery_steps_outside_a_bounded_pass() -> list[int]:
    tree = ast.parse((SRC / "teatree" / "loop" / "tick_recovery.py").read_text(encoding="utf-8"))
    bounded = {
        id(inner)
        for node in ast.walk(tree)
        if isinstance(node, ast.With) and any(_calls(item.context_expr, "bounded_pass") for item in node.items)
        for inner in ast.walk(node)
    }
    steps = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "sweep"
    ]
    assert steps, "the recovery prelude no longer calls its steps as sweep()"
    return [node.lineno for node in steps if id(node) not in bounded]


def _started_ticket_walks_without_a_budget_check() -> list[str]:
    missing = []
    for relative, functions in _STARTED_TICKET_WALKS.items():
        tree = ast.parse((SRC / "teatree" / relative).read_text(encoding="utf-8"))
        defined = {node.name: node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)}
        missing.extend(f"{relative}:{name}" for name in functions if not _calls(defined[name], "pass_spent"))
    return missing


def test_a_bounded_pass_ends_at_its_ceiling_never_outlives_an_enclosing_one_and_is_never_spent_outside(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [1000.0]
    monkeypatch.setattr(tick_budget, "time", SimpleNamespace(time=lambda: now[0], monotonic=lambda: now[0]))
    monkeypatch.delenv(tick_budget.TICK_BUDGET_ENV, raising=False)
    assert not tick_budget.pass_spent()
    with tick_budget.bounded_pass(10.0), tick_budget.bounded_pass(60.0):
        now[0] += 9
        assert not tick_budget.pass_spent()
        now[0] += 1
        assert tick_budget.pass_spent()
    assert not tick_budget.pass_spent()

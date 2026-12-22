"""Every maintenance phase has one declaring mini-loop, or is declared on demand with a creator that really mints it."""

import ast
import importlib.util
from pathlib import Path

import pytest

from teatree.core.modelkit import phases
from teatree.core.modelkit.phases import (
    ARCHITECTURAL_REVIEW_PHASE,
    LOOP_LANE_PHASES,
    MAINTENANCE_PHASES,
    ON_DEMAND_PHASE_CREATORS,
    PERIODIC_LOOP_PHASES,
)
from teatree.loops.registry import iter_loops

_MINT = "create_phase_task"


def _periodic_phases() -> list[str]:
    return [phase for loop in iter_loops() for phase in loop.periodic_phases]


def _phase_named(node: ast.expr) -> str | None:
    """The phase a ``phase=`` argument names: a string literal, or a string constant of the phases module."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name) and isinstance(value := getattr(phases, node.id, None), str):
        return value
    return None


def _called_name(call: ast.Call) -> str:
    func = call.func
    return func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else ""


def _creator_function(creator: str) -> tuple[ast.Module, ast.FunctionDef]:
    """The parsed module and the function a ``"module:function"`` creator names, read from source."""
    module, _, function = creator.partition(":")
    spec = importlib.util.find_spec(module)
    assert spec is not None
    assert spec.origin, f"{creator}: the module has no source file"
    tree = ast.parse(Path(spec.origin).read_text(encoding="utf-8"))
    found = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == function]
    assert found, f"{creator}: the module has no top-level function {function!r}"
    return tree, found[0]


def test_periodic_phase_declarations_cover_the_other_maintenance_phases_once() -> None:
    declared = _periodic_phases()

    assert len(declared) == len(set(declared))
    assert set(declared) == (MAINTENANCE_PHASES - set(ON_DEMAND_PHASE_CREATORS)) | {ARCHITECTURAL_REVIEW_PHASE}


def test_the_periodic_loop_phases_are_exactly_the_phases_the_loops_declare() -> None:
    assert set(_periodic_phases()) == PERIODIC_LOOP_PHASES


def test_the_loop_lane_adds_only_the_cadence_and_on_demand_phases_no_loop_declares() -> None:
    assert set(ON_DEMAND_PHASE_CREATORS) == LOOP_LANE_PHASES - PERIODIC_LOOP_PHASES


def test_an_on_demand_phase_is_a_maintenance_phase_no_loop_declares() -> None:
    on_demand = set(ON_DEMAND_PHASE_CREATORS)

    assert on_demand <= MAINTENANCE_PHASES
    assert not on_demand & set(_periodic_phases())


@pytest.mark.parametrize(("phase", "creator"), sorted(ON_DEMAND_PHASE_CREATORS.items()))
def test_an_on_demand_phase_names_a_creator_that_mints_its_task_and_is_called(phase: str, creator: str) -> None:
    tree, function = _creator_function(creator)

    minted = {
        _phase_named(keyword.value)
        for call in ast.walk(function)
        if isinstance(call, ast.Call) and _called_name(call) == _MINT
        for keyword in call.keywords
        if keyword.arg == "phase"
    }
    called_elsewhere = [
        call
        for call in ast.walk(tree)
        if isinstance(call, ast.Call)
        and _called_name(call) == function.name
        and not function.lineno <= call.lineno <= (function.end_lineno or function.lineno)
    ]

    assert phase in minted, f"{creator} does not call {_MINT}(phase={phase!r})"
    assert called_elsewhere, f"{creator} is never called"

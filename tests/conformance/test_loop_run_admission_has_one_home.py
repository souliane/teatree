"""Periodic and shared runs use the same booking entry point and the registered phase vocabulary."""

import ast
from collections.abc import Iterator
from pathlib import Path

from teatree.config.declaration import declared_fields
from teatree.config.settings import UserSettings
from teatree.core.modelkit import phases
from teatree.core.modelkit.loop_run_registry import LOOP_RUN_DUTIES
from teatree.core.modelkit.loop_runs import loop_run_leases, periodic_loop_kind
from teatree.core.modelkit.phases import CARD_SERVING_PHASES, DIRECTIVE_INTERPRETING_PHASE, LOOP_LANE_PHASES
from teatree.loops.registry import iter_loops
from tests.conformance._src_tree import SRC_DIR, package_modules, src_modules

_LOOP_CONSTANTS = frozenset({"PERIODIC_LOOP_PHASES", "LOOP_LANE_PHASES", "LOOP_TASK_FRESHNESS"})
_CADENCE = "PhaseCadence"
_MINTED_WITHOUT_A_CADENCE = {"docs_refresh", DIRECTIVE_INTERPRETING_PHASE, *CARD_SERVING_PHASES}
_CADENCE_LANE_PHASES = LOOP_LANE_PHASES - _MINTED_WITHOUT_A_CADENCE
_DOORS = {
    "LOOP_LANE_PHASES": {"core/modelkit/phases.py", "core/managers_admission.py"},
    "PERIODIC_LOOP_PHASES": {
        "core/modelkit/phases.py",
        "core/modelkit/loop_runs.py",
        "core/modelkit/loop_run_registry.py",
    },
    "_review_row_q": {"core/managers_admission.py"},
}
_BOOKING = "record_measured_admission"


def _mentioning(*needles: str) -> Iterator[tuple[str, ast.Module]]:
    """Every module of the package, the instance-owned ones too, whose text names one of *needles*."""
    for relative, tree in package_modules().items():
        text = (SRC_DIR / relative).read_text(encoding="utf-8")
        if any(needle in text for needle in needles):
            yield relative, tree


def _relative(path: Path) -> str:
    return path.relative_to(SRC_DIR).as_posix()


def _functions(tree: ast.Module, names: set[str]) -> list[ast.FunctionDef]:
    return [node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef) and node.name in names]


def test_the_loop_lane_has_no_setting_and_no_number_beside_its_phases() -> None:
    active = {key for key in declared_fields(UserSettings) if "loop_lane" in key or "loop_seat" in key}
    constants = {
        name for name in vars(phases) if ("LOOP" in name or name.startswith("loop_")) and name not in _LOOP_CONSTANTS
    }

    assert not active, f"a setting names the loop lane: {sorted(active)}"
    assert not constants, f"a loop constant the lane does not need: {sorted(constants)}"


def _references(tree: ast.AST, name: str) -> bool:
    return any(
        (isinstance(node, ast.Name) and node.id == name)
        or (isinstance(node, ast.Attribute) and node.attr == name)
        or (isinstance(node, ast.alias) and node.name == name)
        for node in ast.walk(tree)
    )


def test_membership_and_booking_have_one_door_each() -> None:
    doors = {name: {path for path, tree in _mentioning(name) if _references(tree, name)} for name in _DOORS}
    bookers = {
        (path, node.name)
        for path, tree in _mentioning(_BOOKING)
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name != _BOOKING and _references(node, _BOOKING)
    }

    assert doors == _DOORS
    assert bookers == {("core/agent_admission.py", "_book")}


def test_periodic_and_shared_tasks_use_the_same_measured_booking() -> None:
    tree = next(tree for path, tree in src_modules() if _relative(path) == "core/agent_admission.py")
    (admit,) = _functions(tree, {"admit"})
    (book,) = _functions(tree, {"_book"})

    assert _references(admit, "_book")
    assert not _references(admit, "_book_loop")
    assert {path for path, tree in _mentioning(_BOOKING) if _functions(tree, {_BOOKING})} == {
        "core/managers_admission.py"
    }
    assert _references(book, "record_measured_admission")


def test_loop_declarations_route_every_duty_and_supply_every_run_place() -> None:
    loops = {loop.name: loop for loop in iter_loops()}
    assert set(loop_run_leases()) == set(LOOP_RUN_DUTIES) <= loops.keys()
    for kind, duty in LOOP_RUN_DUTIES.items():
        assert loops[kind].periodic_phases == duty.phases
        assert all(periodic_loop_kind(phase) == kind for phase in duty.phases)
        assert all(periodic_loop_kind(phase, kind) == kind for phase in duty.contextual_phases)
        assert not any(
            isinstance(node, ast.keyword) and node.arg == "periodic_phases"
            for path, tree in _mentioning("periodic_phases=")
            if path.startswith("loops/") and path.endswith("/loop.py")
            for node in ast.walk(tree)
        )


def test_the_pin_sees_a_second_door_to_the_lane_membership() -> None:
    planted = ast.parse("from teatree.core.modelkit.phases import LOOP_LANE_PHASES\nlane = phase in LOOP_LANE_PHASES\n")

    assert _references(planted, "LOOP_LANE_PHASES")


def _module_strings(tree: ast.Module) -> dict[str, str]:
    return {
        target.id: node.value.value
        for node in tree.body
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)
        for target in node.targets
        if isinstance(target, ast.Name)
    }


def _cadence_phases(tree: ast.Module) -> list[tuple[int, str]]:
    local = _module_strings(tree)
    named = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and getattr(node.func, "id", "") == _CADENCE):
            continue
        for keyword in node.keywords:
            if keyword.arg != "phase":
                continue
            value = keyword.value
            if isinstance(value, ast.Constant):
                named.append((node.lineno, str(value.value)))
            elif isinstance(value, ast.Name):
                named.append((node.lineno, local.get(value.id) or str(getattr(phases, value.id, value.id))))
    return named


def test_every_phase_a_scanner_queues_on_a_cadence_is_a_loop_lane_phase() -> None:
    queued = [
        (f"{path}:{line}", phase) for path, tree in _mentioning(f"{_CADENCE}(") for line, phase in _cadence_phases(tree)
    ]

    assert {phase for _where, phase in queued} >= _CADENCE_LANE_PHASES, "the walk no longer finds the cadence callers"
    assert not [where for where, phase in queued if phase not in LOOP_LANE_PHASES]


def test_the_pin_sees_a_cadence_phase_outside_the_lane() -> None:
    planted = ast.parse("def scan():\n    return PhaseCadence('acme', phase='some_new_loop_phase')\n")

    assert _cadence_phases(planted) == [(2, "some_new_loop_phase")]

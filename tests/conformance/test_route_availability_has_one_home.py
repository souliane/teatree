"""A route's availability is decided by one pool-scoped reader, which alone reads the durable holds."""

import ast
from pathlib import Path

from tests.conformance._src_tree import python_files

SRC = Path(__file__).resolve().parents[2] / "src"
HOME = "teatree/agents/skill_routing.py"
DECIDER = "route_availability"
DECIDER_CALLERS = ["teatree/agents/harness_registry.py:select_harness"]
HOLD_MODELS = {"AgentRouteAvailability", "AgentAccountRouteAvailability"}
HOLD_QUERIERS = [
    f"{HOME}:_hold_storage",
    "teatree/core/factory/route_health.py:_held_lines",
    "teatree/core/models/agent_route_availability.py:forget_harness",
]


def _named(node: ast.AST) -> str:
    return node.id if isinstance(node, ast.Name) else node.attr if isinstance(node, ast.Attribute) else ""


def _callers(root: Path, name: str) -> list[str]:
    found: list[str] = []
    for path in python_files(root):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for function in ast.walk(tree):
            if not isinstance(function, ast.FunctionDef):
                continue
            if any(isinstance(node, ast.Call) and _named(node.func) == name for node in ast.walk(function)):
                found.append(f"{path.relative_to(root)}:{function.name}")
    return sorted(set(found))


def _hold_queriers(root: Path) -> list[str]:
    """Every function using either durable hold manager."""
    found = []
    for path in python_files(root):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        found.extend(
            f"{path.relative_to(root)}:{function.name}"
            for function in ast.walk(tree)
            if isinstance(function, ast.FunctionDef)
            and any(
                isinstance(node, ast.Attribute) and node.attr == "objects" and _named(node.value) in HOLD_MODELS
                for node in ast.walk(function)
            )
        )
    return sorted(found)


def test_one_decision_answers_whether_a_route_can_serve_its_pool() -> None:
    assert _callers(SRC, DECIDER) == DECIDER_CALLERS


def test_only_the_reader_queries_the_durable_holds() -> None:
    assert _hold_queriers(SRC) == HOLD_QUERIERS


def test_the_scans_see_a_second_reader(tmp_path: Path) -> None:
    (tmp_path / "preview.py").write_text(
        "def held(candidate):\n"
        "    return AgentRouteAvailability.objects.filter(harness=candidate).exists()\n"
        "def offered(scope, candidate):\n"
        "    return route_availability(scope, candidate, lambda: None).reason is None\n",
        encoding="utf-8",
    )

    assert _callers(tmp_path, DECIDER) == ["preview.py:offered"]
    assert _hold_queriers(tmp_path) == ["preview.py:held"]

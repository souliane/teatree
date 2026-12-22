"""A claim of a worker generation that no longer runs is named in one place, and a stop signal checkpoints in one."""

import ast
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[2] / "src" / "teatree"
SWEEPS = "core/managers_task_sweeps.py"
STALE_REVIEWS = "core/review/stale_tasks.py"
HOME = "displaced_generation_claim_q"
REGISTRY = "WorkerGeneration"
CHECKPOINT = "checkpoint_executor_threads"
CHECKPOINT_CALLERS = {"loops/worker.py"}


def _tree() -> list[tuple[str, ast.Module]]:
    return [(path.relative_to(SRC).as_posix(), ast.parse(path.read_text())) for path in SRC.rglob("*.py")]


def _names(node: ast.AST) -> str:
    match node:
        case ast.Name(id=name):
            return name
        case ast.Attribute(attr=attr):
            return attr
        case ast.Constant(value=str() as text):
            return text
        case ast.alias(name=name):
            return name
        case _:
            return ""


def _registry_readers(tree: ast.Module) -> list[int]:
    """Lines naming the generation registry, outside the one function that reads its states."""
    home_lines = {
        line
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == HOME
        for line in range(node.lineno, (node.end_lineno or node.lineno) + 1)
    }
    return sorted(
        node.lineno
        for node in ast.walk(tree)
        if _names(node) == REGISTRY and getattr(node, "lineno", 0) not in home_lines
    )


def _checkpoint_calls(tree: ast.Module) -> list[int]:
    return [node.lineno for node in ast.walk(tree) if isinstance(node, ast.Call) and _names(node.func) == CHECKPOINT]


@pytest.mark.parametrize("module", [SWEEPS, STALE_REVIEWS])
def test_the_registry_states_are_read_only_inside_the_displaced_claim_home(module: str) -> None:
    tree = dict(_tree())[module]

    assert _registry_readers(tree) == [], module


def test_the_home_is_read_by_the_orphan_sweeps_and_the_stale_review_sweep() -> None:
    modules = dict(_tree())
    reads = {
        module: any(_names(node) == HOME for node in ast.walk(modules[module]) if not isinstance(node, ast.FunctionDef))
        for module in (SWEEPS, STALE_REVIEWS)
    }

    assert reads == {SWEEPS: True, STALE_REVIEWS: True}
    assert any(isinstance(node, ast.FunctionDef) and node.name == HOME for node in ast.walk(modules[SWEEPS])), (
        "the home is gone"
    )


def test_a_second_reader_of_the_registry_states_is_caught() -> None:
    planted = ast.parse("def other() -> None:\n    WorkerGeneration.objects.filter(state='failed')\n")

    assert _registry_readers(planted) == [2]


def test_runs_are_checkpointed_for_an_exit_only_by_the_worker() -> None:
    callers = {module for module, tree in _tree() if _checkpoint_calls(tree)}

    assert callers == CHECKPOINT_CALLERS


def test_a_second_checkpoint_caller_is_caught() -> None:
    assert _checkpoint_calls(ast.parse("checkpoint_executor_threads([], 'r', 1.0, c, d)\n")) == [1]

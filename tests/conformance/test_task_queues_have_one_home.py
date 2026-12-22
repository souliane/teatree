"""Every django-tasks queue name and the queue allowlist are written once, in ``teatree.task_queues``."""

import ast
from collections.abc import Iterator
from pathlib import Path

from teatree import task_queues
from tests.conformance._src_tree import parsed_file, python_files, walk_nodes

ROOT = Path(__file__).resolve().parents[2]
HOME = ROOT / "src" / "teatree" / "task_queues.py"
SCANNED = ("src", "tests")
QUEUE_NAMES = frozenset(task_queues.TASK_QUEUES)


def _modules() -> Iterator[tuple[Path, ast.Module]]:
    # Keep source trees for reuse and stream test trees to limit peak memory per worker.
    paths = sorted(path for top in SCANNED for path in python_files(ROOT / top) if path != HOME)
    for path in paths:
        yield path, parsed_file(path)


def _queue_literals(node: ast.AST) -> set[str]:
    return {
        sub.value
        for sub in ast.walk(node)
        if isinstance(sub, ast.Constant) and isinstance(sub.value, str) and sub.value in QUEUE_NAMES
    }


def _where(path: Path, node: ast.AST) -> str:
    return f"{path.relative_to(ROOT)}:{getattr(node, 'lineno', 0)}"


def test_no_queues_setting_types_a_queue_name_outside_the_home() -> None:
    copies = [
        _where(path, value)
        for path, tree in _modules()
        for node in walk_nodes(tree)
        if isinstance(node, ast.Dict)
        for key, value in zip(node.keys, node.values, strict=True)
        if isinstance(key, ast.Constant) and key.value == "QUEUES" and _queue_literals(value)
    ]
    assert copies == [], "build TASKS with teatree.task_queues.tasks_setting() instead of a typed-out queue list"


def test_no_queue_constant_is_assigned_a_queue_name_outside_the_home() -> None:
    copies = [
        _where(path, node)
        for path, tree in _modules()
        for node in walk_nodes(tree)
        if isinstance(node, ast.Assign | ast.AnnAssign)
        and node.value is not None
        and any(
            isinstance(target, ast.Name) and "QUEUE" in target.id
            for target in (node.targets if isinstance(node, ast.Assign) else [node.target])
        )
        and isinstance(node.value, ast.Constant)
        and node.value.value in QUEUE_NAMES
    ]
    assert copies == [], "import the queue name from teatree.task_queues"

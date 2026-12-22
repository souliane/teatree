"""Every ``execute_task`` job is queued by ``enqueue_execution``, the one place that refuses a second job per task."""

import ast
from collections.abc import Iterator

from tests.conformance._src_tree import REPO_ROOT, python_files

SRC_ROOT = REPO_ROOT / "src"
ENQUEUE_HOME = "teatree/core/task_dispatch.py:enqueue_execution"


def _receiver_names(node: ast.expr) -> Iterator[str]:
    while True:
        match node:
            case ast.Call(func=inner):
                node = inner
            case ast.Attribute(value=inner, attr=name):
                yield name
                node = inner
            case ast.Name(id=name):
                yield name
                return
            case _:
                return


class _EnqueueSites(ast.NodeVisitor):
    def __init__(self) -> None:
        self.owner = "<module>"
        self.found: list[str] = []

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        outer, self.owner = self.owner, node.name
        self.generic_visit(node)
        self.owner = outer

    def visit_Call(self, node: ast.Call) -> None:
        func = node.func
        if isinstance(func, ast.Attribute) and func.attr == "enqueue" and "execute_task" in _receiver_names(func.value):
            self.found.append(self.owner)
        self.generic_visit(node)


def _enqueue_sites(tree: ast.Module) -> list[str]:
    sites = _EnqueueSites()
    sites.visit(tree)
    return sites.found


def test_only_enqueue_execution_queues_an_execute_task_job() -> None:
    found = {
        f"{path.relative_to(SRC_ROOT).as_posix()}:{owner}"
        for path in python_files(SRC_ROOT)
        if "execute_task" in (source := path.read_text(encoding="utf-8"))
        for owner in _enqueue_sites(ast.parse(source, filename=str(path)))
    }

    assert found == {ENQUEUE_HOME}


def test_the_pin_sees_every_spelling_of_an_execute_task_enqueue() -> None:
    planted = ast.parse(
        "def direct(pk):\n"
        "    execute_task.enqueue(pk, 'coding')\n"
        "def routed(pk):\n"
        "    execute_task.using(queue_name='cheap').enqueue(pk, 'coding')\n"
        "def through_module(pk):\n"
        "    tasks.execute_task.using(queue_name='default').enqueue(pk, 'coding')\n"
        "def teardown(pk):\n"
        "    execute_teardown.enqueue(pk)\n"
    )

    assert _enqueue_sites(planted) == ["direct", "routed", "through_module"]

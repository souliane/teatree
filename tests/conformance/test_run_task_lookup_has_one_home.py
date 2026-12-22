"""The task a run acts for is looked up in one place, ``Task.objects.task_of_this_run``."""

import ast

import pytest

from teatree.utils.env import RUN_TASK_ENV
from tests.conformance._src_tree import every_src_module

HOME = {("teatree/core/managers.py", "TaskTableManager.task_of_this_run")}
_TASK_QUERY_CLASSES = {"TaskQuerySet", "TaskTableManager"}
_DEFINITIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


def _reads_the_run_task_variable(scope: ast.AST) -> bool:
    return any(
        (isinstance(node, ast.Name) and node.id == "RUN_TASK_ENV")
        or (isinstance(node, ast.Attribute) and node.attr == "RUN_TASK_ENV")
        or (isinstance(node, ast.Constant) and node.value == RUN_TASK_ENV)
        for node in ast.walk(scope)
    )


def _queries_tasks(scope: ast.AST, owner: str) -> bool:
    if owner in _TASK_QUERY_CLASSES and any(
        isinstance(node, ast.Name) and node.id == "self" for node in ast.walk(scope)
    ):
        return True
    return any(
        isinstance(node, ast.Attribute)
        and node.attr in {"objects", "_default_manager"}
        and isinstance(node.value, ast.Name)
        and node.value.id == "Task"
        for node in ast.walk(scope)
    )


def _lookups(tree: ast.Module) -> set[str]:
    owners = {item: node.name for node in ast.walk(tree) if isinstance(node, ast.ClassDef) for item in node.body}
    scopes: list[tuple[str, str, ast.AST]] = [
        (f"{owners[node]}.{node.name}" if node in owners else node.name, owners.get(node, ""), node)
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
    ]
    scopes.append(("<module>", "", ast.Module([s for s in tree.body if not isinstance(s, _DEFINITIONS)], [])))
    return {
        name for name, owner, scope in scopes if _reads_the_run_task_variable(scope) and _queries_tasks(scope, owner)
    }


def test_only_the_home_looks_up_the_task_of_a_run() -> None:
    lookups = {(path, name) for path, tree in every_src_module() for name in _lookups(tree)}

    assert lookups == HOME


@pytest.mark.parametrize(
    "second",
    [
        (
            "def _ticket_named(ref):\n    task_id = os.environ.get(RUN_TASK_ENV)\n"
            '    return Task.objects.select_related("ticket").filter(pk=task_id).first()'
        ),
        'def own():\n    return Task._default_manager.get(pk=os.environ["FACTORY_TASK_ID"])',
        "TASK = Task.objects.filter(pk=env.RUN_TASK_ENV).first()",
        "class TaskQuerySet:\n    def mine(self):\n        return self.filter(pk=getenv(RUN_TASK_ENV)).first()",
    ],
)
def test_a_second_lookup_is_seen(second: str) -> None:
    assert _lookups(ast.parse(second))


def test_reading_the_variable_apart_from_a_task_query_is_not_a_lookup() -> None:
    apart = "def actor():\n    return os.environ.get(RUN_TASK_ENV)\n\ndef tasks():\n    return Task.objects.all()\n"

    assert not _lookups(ast.parse(apart))

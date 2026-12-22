"""One function builds what a child of a checkout's test run starts from; nothing else hands a child the slot's own."""

import ast
import inspect
from collections.abc import Iterator
from types import ModuleType

import pytest

from teatree.agent_sandbox import slot_tests
from teatree.ticket_database import checkout_pytest, slot_test_db

BUILDER = "checkout_environment"
MAY_READ_THE_SLOT = {
    BUILDER,
    "checkout_here",
    "_pytest_options",
    "pytest_config",
    "_reached_server",
    "_run_checkout",
    "from_env",
}
CHILD_STARTS = {"subprocess.run", "subprocess.Popen", "TextPipe.spawn"}
PROCESS_READS = {"environ", "getenv"}
# Lists the checkout's files with git and starts nothing of the test run.
STARTS_NO_TEST_CHILD = {"_fingerprinted_files"}
PROCESS_ENVIRONMENT = "os.environ"
SLOT = "source"


def _ancestors(node: ast.AST, parent: dict[ast.AST, ast.AST]) -> Iterator[ast.AST]:
    while node in parent:
        node = parent[node]
        yield node


def _callee(call: ast.Call) -> str:
    return ast.unparse(call.func).rpartition(".")[2]


def _handed_on(expression: ast.AST, holder: ast.AST | None) -> bool:
    match holder:
        case ast.Assign(targets=[ast.Name(id=name)]):
            return name == SLOT
        case ast.Call() if expression in holder.args:
            return _callee(holder) in MAY_READ_THE_SLOT
        case ast.Attribute(attr="get"):
            return True
    return False


def environment_leaks(text: str) -> list[str]:
    tree = ast.parse(text)
    parent = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    in_functions = {inner for node in ast.walk(tree) if isinstance(node, ast.FunctionDef) for inner in ast.walk(node)}
    leaks = [
        f"module: {ast.unparse(parent[node])[:80]}"
        for node in ast.walk(tree)
        if node not in in_functions and isinstance(node, ast.Attribute) and ast.unparse(node) == PROCESS_ENVIRONMENT
    ]
    for function in (node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)):
        defaults = [
            node
            for node in ast.walk(function)
            if isinstance(node, ast.IfExp) and PROCESS_ENVIRONMENT in ast.unparse(node)
        ]
        slot_names = {SLOT} | {
            name.id for default in defaults for name in ast.walk(default.orelse) if isinstance(name, ast.Name)
        }
        for node in ast.walk(function):
            if isinstance(node, ast.Call):
                called = ast.unparse(node.func)
                handed = [keyword.value for keyword in node.keywords if keyword.arg == "env"]
                unhanded = called in CHILD_STARTS and (not handed or ast.unparse(handed[0]) == "None")
                if called in PROCESS_READS or (unhanded and function.name not in STARTS_NO_TEST_CHILD):
                    leaks.append(f"{function.name}: {ast.unparse(node)[:80]}")
            reads_the_slot = (
                isinstance(node, ast.Name) and node.id in slot_names and isinstance(node.ctx, ast.Load)
            ) or (isinstance(node, ast.Attribute) and ast.unparse(node) == PROCESS_ENVIRONMENT)
            if not reads_the_slot or function.name == BUILDER:
                continue
            default = next((ancestor for ancestor in _ancestors(node, parent) if ancestor in defaults), None)
            if (
                default is None
                and isinstance(parent[node], ast.Attribute)
                and ast.unparse(parent[node]) == PROCESS_ENVIRONMENT
            ):
                continue
            expression = default or node
            if not _handed_on(expression, parent.get(expression)):
                leaks.append(f"{function.name}: {ast.unparse(parent[expression])[:80]}")
    return leaks


class TestOneFunctionBuildsTheChildEnvironment:
    @pytest.mark.parametrize("module", [slot_tests, slot_test_db, checkout_pytest])
    def test_no_other_code_of_the_run_copies_or_hands_out_the_slot_s_environment(self, module: ModuleType) -> None:
        assert environment_leaks(inspect.getsource(module)) == []

    @pytest.mark.parametrize(
        ("module", "written", "instead"),
        [
            (slot_tests, "slot = checkout_environment(source)", "slot = dict(source)"),
            (slot_tests, "slot = checkout_environment(source)", "slot = os.environ.copy()"),
            (slot_tests, "slot = checkout_environment(source)", "slot = {**source}"),
            (slot_tests, "env=environment, check=False", "env=env, check=False"),
            (slot_tests, ", env=environment, check=False", ", check=False"),
            (slot_tests, "env=environment, check=False", "env=None, check=False"),
            (slot_tests, "", "\nSLOT = dict(os.environ)\n"),
            (slot_tests, "env=env,\n        pass_fds=locks,", "env=source,\n        pass_fds=locks,"),
            (slot_test_db, "env=self.env,\n                capture_output=True,", "capture_output=True,"),
            (slot_test_db, "env=self.env,\n                capture_output=True,", "env=dict(environ()),"),
            (
                checkout_pytest,
                "",
                "\ndef another_builder():\n    return {name: os.environ[name] for name in os.environ}\n",
            ),
        ],
        ids=[
            "dict of the slot",
            "copy of the process environment",
            "spread of the slot",
            "the caller's environment handed to a child",
            "a child started with no environment",
            "a child started with None for its environment",
            "a copy of the process environment at module level",
            "the slot handed to a child",
            "a child of the database started with no environment",
            "the scope's environment read beside the builder",
            "a builder in another module",
        ],
    )
    def test_each_way_around_the_builder_is_reported(self, module: ModuleType, written: str, instead: str) -> None:
        text = inspect.getsource(module)
        assert written in text

        changed = text.replace(written, instead, 1) if written else text + instead

        assert environment_leaks(changed)

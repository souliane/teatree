"""A forge write lands on a 2xx only, decided by ``write_landed``; no forge write path decides it a second way.

Scoped to the forge write paths: the writer, the write guard and the approvers, and every module that already decides
a landing through ``write_landed``. A status comparison there is a second rule; an httpx answer flag (``is_error``,
``is_success``, ...) is one in a write package, and elsewhere in each function that sends through the forge-write guard
or judges through ``write_landed``. A read (a GET beside the write entry, a job trace, a login probe) keeps its own.
"""

import ast
from collections.abc import Iterator
from pathlib import Path

from tests.conformance._src_tree import parsed_file, python_files

SRC = Path(__file__).resolve().parents[2] / "src"
HOME = "teatree/utils/write_landing.py"
RULE_MODULE = "teatree.utils.write_landing"
WRITE_PACKAGES = ("teatree/forge_writer/", "teatree/forge_writes/", "teatree/approvals/")
WRITE_ENTRIES = frozenset({"write_landed", "forge_write_hook"})
ANSWER_FLAGS = frozenset(
    {"is_success", "is_error", "is_client_error", "is_server_error", "is_redirect", "is_informational"}
)
_RANGE_BOUNDS = frozenset({199, 200, 299, 300})
_ORDERINGS = (ast.Lt, ast.LtE, ast.Gt, ast.GtE)
_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)


def _imports_the_rule(tree: ast.Module) -> bool:
    return any(
        (isinstance(node, ast.ImportFrom) and node.module == RULE_MODULE)
        or (isinstance(node, ast.Import) and any(alias.name == RULE_MODULE for alias in node.names))
        for node in ast.walk(tree)
    )


def _is_constant(node: ast.AST, values: frozenset[int]) -> bool:
    return isinstance(node, ast.Constant) and node.value in values


def _hundreds(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.BinOp) and isinstance(node.op, ast.FloorDiv) and _is_constant(node.right, frozenset({100}))
    )


def _two_hundreds_range(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "range"
        and bool(node.args)
        and _is_constant(node.args[0], frozenset({200}))
    )


def _compares_a_status(node: ast.AST) -> bool:
    if not isinstance(node, ast.Compare):
        return False
    operands = (node.left, *node.comparators)
    ordered = any(isinstance(op, _ORDERINGS) for op in node.ops)
    return (
        (ordered and any(_is_constant(operand, _RANGE_BOUNDS) for operand in operands))
        or (any(map(_hundreds, operands)) and any(_is_constant(operand, frozenset({2})) for operand in operands))
        or any(map(_two_hundreds_range, operands))
    )


def _called_name(func: ast.expr) -> str:
    if isinstance(func, ast.Name):
        return func.id
    return func.attr if isinstance(func, ast.Attribute) else ""


def _sends_a_write(unit: ast.AST) -> bool:
    return any(isinstance(node, ast.Call) and _called_name(node.func) in WRITE_ENTRIES for node in ast.walk(unit))


def _outermost_functions(node: ast.AST) -> Iterator[ast.FunctionDef | ast.AsyncFunctionDef]:
    for child in ast.iter_child_nodes(node):
        if isinstance(child, _FUNCTIONS):
            yield child
        else:
            yield from _outermost_functions(child)


def _answer_flags(tree: ast.Module, *, write_package: bool) -> list[int]:
    owner: dict[ast.AST, ast.AST] = {node: unit for unit in _outermost_functions(tree) for node in ast.walk(unit)}
    return [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute)
        and node.attr in ANSWER_FLAGS
        and (write_package or _sends_a_write(owner.get(node, tree)))
    ]


def _second_rules(root: Path) -> list[str]:
    found = []
    for path in python_files(root):
        relative = path.relative_to(root).as_posix()
        tree = parsed_file(path)
        write_package = relative.startswith(WRITE_PACKAGES)
        if relative == HOME or not (write_package or _imports_the_rule(tree)):
            continue
        comparisons = [node.lineno for node in ast.walk(tree) if _compares_a_status(node)]
        lines = sorted([*comparisons, *_answer_flags(tree, write_package=write_package)])
        found += [f"{relative}:{line}" for line in lines]
    return found


def test_no_forge_write_path_decides_a_landing_but_through_write_landed() -> None:
    assert _second_rules(SRC) == []


def test_the_scan_sees_each_second_rule_on_a_write_path_and_leaves_a_read_alone(tmp_path: Path) -> None:
    planted = {
        "teatree/forge_writer/second.py": (
            "if response.is_success:\n"
            "    landed = httpx.codes.is_success(status)\n"
            "ok = 200 <= response.status_code < 300\n"
            "ok = status // 100 == 2\n"
            "ok = status in range(200, 300)\n"
            "if response.is_error:\n"
            "    raise Refused(response)\n"
            "ok = status == httpx.codes.OK\n"
        ),
        "teatree/backends/gitlab/writer.py": (
            "from teatree.utils.write_landing import write_landed\n"
            "ok = write_landed(code) or response.is_success\n"
            "def read(url):\n"
            "    response = send('GET', url)\n"
            "    if response.is_error:\n"
            "        raise Unread(url)\n"
            "def write(url, body):\n"
            "    response = forge_write_hook(required=True).write(url, body)\n"
            "    if response.is_error:\n"
            "        raise Refused(response)\n"
        ),
        "teatree/backends/gitlab/trace.py": "if response.is_success:\n    text = response.text\n",
        HOME: "def write_landed(status):\n    return httpx.codes.is_success(status)\n",
    }
    for relative, text in planted.items():
        (tmp_path / relative).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / relative).write_text(text, encoding="utf-8")

    assert _second_rules(tmp_path) == [
        "teatree/backends/gitlab/writer.py:2",
        "teatree/backends/gitlab/writer.py:9",
        "teatree/forge_writer/second.py:1",
        "teatree/forge_writer/second.py:2",
        "teatree/forge_writer/second.py:3",
        "teatree/forge_writer/second.py:4",
        "teatree/forge_writer/second.py:5",
        "teatree/forge_writer/second.py:6",
    ]

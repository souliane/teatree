"""A merge request is open when it reads "opened" and no draft, decided only by ``not_open_refusal``."""

import ast
from pathlib import Path

from tests.conformance._src_tree import parsed_file, python_files

SRC = Path(__file__).resolve().parents[2] / "src"
HOME = "teatree/backends/gitlab/merge_request_approval.py"
_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)
_COLLECTIONS = (ast.Set, ast.Tuple, ast.List)


def _is_opened(node: ast.expr) -> bool:
    values = node.elts if isinstance(node, _COLLECTIONS) else [node]
    return any(isinstance(value, ast.Constant) and value.value == "opened" for value in values)


def _compares_to_opened(node: ast.AST) -> bool:
    return isinstance(node, ast.Compare) and any(map(_is_opened, (node.left, *node.comparators)))


def _reads_draft(node: ast.AST) -> bool:
    if isinstance(node, ast.Subscript):
        return isinstance(node.slice, ast.Constant) and node.slice.value == "draft"
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "get"
        and bool(node.args)
        and isinstance(node.args[0], ast.Constant)
        and node.args[0].value == "draft"
    )


def _open_rule_copies(root: Path) -> list[str]:
    found = []
    for path in python_files(root):
        relative = path.relative_to(root).as_posix()
        if relative == HOME:
            continue
        for function in (node for node in ast.walk(parsed_file(path)) if isinstance(node, _FUNCTIONS)):
            inside = list(ast.walk(function))
            if any(map(_compares_to_opened, inside)) and any(map(_reads_draft, inside)):
                found.append(f"{relative}:{function.lineno}")
    return found


def test_no_function_but_the_home_decides_a_merge_request_is_open() -> None:
    assert _open_rule_copies(SRC) == []


def test_the_scan_sees_a_second_copy_of_the_rule(tmp_path: Path) -> None:
    (tmp_path / "second.py").write_text(
        "def is_open(detail):\n"
        '    return detail.get("state") == "opened" and not detail.get("draft")\n'
        "def refused(mr):\n"
        '    return mr["state"] not in {"opened"} or mr["draft"]\n'
        "def merged(detail):\n"
        '    return detail.get("state") == "merged" and not detail.get("draft")\n'
        "def opened(detail):\n"
        '    return detail.get("state") == "opened"\n',
        encoding="utf-8",
    )

    assert _open_rule_copies(tmp_path) == ["second.py:1", "second.py:3"]

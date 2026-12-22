"""Reading the Slack message at exactly one timestamp has one home: ``dm_history.read_single_message``."""

import ast
from collections.abc import Iterable
from pathlib import Path

from tests.conformance._src_tree import every_src_module, parsed_modules

HOME_MODULE = "teatree/backends/slack/dm_history.py"
HOME = "read_single_message"


def _reads_ts(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "get"
        and bool(node.args)
        and isinstance(node.args[0], ast.Constant)
        and node.args[0].value == "ts"
    )


def _fetches_a_message(node: ast.AST) -> bool:
    return isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "fetch_message"


def _compares_a_ts(function: ast.AST) -> bool:
    return any(
        isinstance(node, ast.Compare) and any(_reads_ts(part) for part in ast.walk(node)) for node in ast.walk(function)
    )


def _functions(tree: ast.Module) -> Iterable[ast.FunctionDef | ast.AsyncFunctionDef]:
    return (node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef))


def _rechecked_reads(modules: Iterable[tuple[str, ast.Module]]) -> list[str]:
    return [
        f"{path}:{function.name}"
        for path, tree in modules
        for function in _functions(tree)
        if any(_fetches_a_message(node) for node in ast.walk(function)) and _compares_a_ts(function)
    ]


def test_no_reader_of_a_fetched_message_checks_its_ts_again() -> None:
    assert _rechecked_reads(every_src_module()) == []


def test_the_home_keeps_only_the_message_at_the_asked_ts() -> None:
    tree = dict(every_src_module())[HOME_MODULE]

    assert [function.name for function in _functions(tree) if _compares_a_ts(function)] == [HOME]


def test_the_scan_sees_a_second_home(tmp_path: Path) -> None:
    (tmp_path / "copied.py").write_text(
        'def read(b, c, t):\n    m = b.fetch_message(channel=c, ts=t)\n    return m.get("ts") == t\n', encoding="utf-8"
    )
    (tmp_path / "apart.py").write_text(
        "def read(b, c, t):\n    return b.fetch_message(channel=c, ts=t)\n\n\n"
        'def same(m, t):\n    return m.get("ts") == t\n',
        encoding="utf-8",
    )
    planted = ((path.relative_to(tmp_path).as_posix(), tree) for path, tree in parsed_modules(tmp_path))

    assert _rechecked_reads(planted) == ["copied.py:read"]

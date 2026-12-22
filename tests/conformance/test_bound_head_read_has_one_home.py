"""A read that must hold at one forge head checks that head around it through the ``sha_bind`` readers alone."""

import ast
from collections.abc import Iterable

from tests.conformance._src_tree import every_src_module

_HEAD_READERS = frozenset({"live_head_read", "live_head_sha", "fetch_live_head_sha"})


def _head_reads(function: ast.FunctionDef | ast.AsyncFunctionDef) -> int:
    return sum(
        isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in _HEAD_READERS
        for node in ast.walk(function)
    )


def _rereading_sites(modules: Iterable[tuple[str, ast.Module]]) -> list[str]:
    return [
        f"{path}:{node.lineno}"
        for path, tree in modules
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and _head_reads(node) > 1
    ]


def test_no_function_reads_the_live_head_twice_around_a_read() -> None:
    assert _rereading_sites(every_src_module()) == []


def test_the_scan_sees_a_hand_written_bound_read() -> None:
    planted = {
        "teatree/core/gates/copy.py": (
            "def diff(query):\n"
            "    head = query.live_head_read()\n"
            "    paths = query.pr_changed_paths()\n"
            "    return paths if head == query.live_head_read() else []\n"
        ),
        "teatree/core/merge/routed.py": (
            "def diff(query):\n"
            "    head = query.live_head_sha()\n"
            "    return read_at_bound_head(head, query.live_head_sha, query.pr_changed_paths)\n"
        ),
    }

    assert _rereading_sites((name, ast.parse(source)) for name, source in planted.items()) == [
        "teatree/core/gates/copy.py:1"
    ]

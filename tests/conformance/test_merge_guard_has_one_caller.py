"""The overlay merge guard on an approved merge request is asked from one module, so an approval decides one merge."""

import ast

from tests.conformance._src_tree import every_src_module

_HOME = "teatree/loop/scanners/gitlab_approvals.py"
_GUARD = "can_auto_merge"


def _asks_the_guard(tree: ast.Module) -> bool:
    return any(
        isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == _GUARD
        for node in ast.walk(tree)
    )


def test_only_the_approvals_scanner_asks_the_merge_guard() -> None:
    assert [path for path, tree in every_src_module() if _asks_the_guard(tree)] == [_HOME]


def test_the_pin_sees_a_second_caller() -> None:
    assert _asks_the_guard(ast.parse("overlay.can_auto_merge(target_ref='a', thread_ref='b')"))

"""Every scanner listing merge requests asks ``core/overlay_ownership.owns_forge_item`` which box they are for."""

import ast

from tests.conformance._src_tree import SRC_DIR, relative_modules, walk_nodes

HOME = "core/overlay_ownership.py"
_LISTINGS = frozenset({"list_my_prs", "list_prs"})
_HOOKS = frozenset({"owns_forge_item", "instance_labels"})


def _modules() -> list[tuple[str, ast.Module]]:
    return list(relative_modules(SRC_DIR).items())


def _is_scanner(tree: ast.Module) -> bool:
    return any(
        isinstance(node, ast.ClassDef)
        and any(isinstance(item, ast.FunctionDef) and item.name == "scan" for item in node.body)
        for node in walk_nodes(tree)
    )


def _lists_merge_requests(tree: ast.Module) -> bool:
    return any(
        isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in _LISTINGS
        for node in walk_nodes(tree)
    )


def _names(tree: ast.Module, name: str) -> bool:
    return any(
        (isinstance(node, ast.Name) and node.id == name) or (isinstance(node, ast.alias) and node.name == name)
        for node in walk_nodes(tree)
    )


def test_every_scanner_that_lists_merge_requests_asks_which_box_owns_them() -> None:
    unasked = [
        relative
        for relative, tree in _modules()
        if (relative.startswith("loop/scanners/") or _is_scanner(tree))
        and _lists_merge_requests(tree)
        and not _names(tree, "owns_forge_item")
    ]

    assert unasked == []


def test_the_ownership_hooks_are_read_in_one_module() -> None:
    readers = {
        relative
        for relative, tree in _modules()
        for node in walk_nodes(tree)
        if (isinstance(node, ast.Constant) and node.value in _HOOKS)
        or (isinstance(node, ast.Attribute) and node.attr in _HOOKS)
    }

    assert readers == {HOME}

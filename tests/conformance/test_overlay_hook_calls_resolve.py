"""Every hook name the code reads off an overlay exists on the one overlay class.

An overlay is one class, so a name read off it that no hook class declares raises ``AttributeError`` at the call
site, on a code path only an overlay-bearing process takes. The walk finds each receiver bound to a registered
overlay and checks the attribute against ``OverlayBase``.
"""

import ast
import textwrap
from collections.abc import Iterator

from teatree.core.overlay import OverlayBase
from tests.conformance._src_tree import REPO_ROOT, SRC_DIR, parsed_modules

_LOADERS = frozenset({"get_overlay", "get_overlay_for_worktree", "get_overlay_for_ticket"})
_REGISTRIES = frozenset({"get_all_overlays", "all_overlays"})
#: Hands each registered overlay to the lambda it is called with.
_ASKS_THE_REGISTRY = "first_offer"


def _call_name(node: ast.expr) -> str:
    if isinstance(node, ast.Call):
        func = node.func
        return func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else ""
    return ""


def _iterates_registry(iterable: ast.expr) -> bool:
    return (
        isinstance(iterable, ast.Call)
        and isinstance(iterable.func, ast.Attribute)
        and iterable.func.attr in {"values", "items"}
        and _call_name(iterable.func.value) in _REGISTRIES
    )


def _overlay_targets(target: ast.expr, iterable: ast.expr) -> Iterator[str]:
    if not _iterates_registry(iterable):
        return
    if isinstance(target, ast.Name):
        yield target.id
    elif isinstance(target, ast.Tuple) and len(target.elts) == 2 and isinstance(target.elts[1], ast.Name):
        yield target.elts[1].id


def _own_nodes(scope: ast.AST) -> Iterator[ast.AST]:
    stack = list(ast.iter_child_nodes(scope))
    while stack:
        node = stack.pop()
        yield node
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            stack.extend(ast.iter_child_nodes(node))


def _is_overlay_annotation(annotation: ast.expr | None) -> bool:
    return annotation is not None and ast.unparse(annotation).strip("'\"") in {"OverlayBase", "OverlayBase | None"}


def _bound_overlay_names(scope: ast.AST) -> set[str]:
    names: set[str] = set()
    if isinstance(scope, ast.FunctionDef | ast.AsyncFunctionDef):
        names.update(
            arg.arg for arg in scope.args.args + scope.args.kwonlyargs if _is_overlay_annotation(arg.annotation)
        )
    for node in _own_nodes(scope):
        if isinstance(node, ast.Assign) and _call_name(node.value) in _LOADERS:
            names.update(target.id for target in node.targets if isinstance(target, ast.Name))
        elif isinstance(node, ast.For | ast.comprehension):
            names.update(_overlay_targets(node.target, node.iter))
        elif _call_name(node) == _ASKS_THE_REGISTRY:
            names.update(arg.arg for of in node.args if isinstance(of, ast.Lambda) for arg in of.args.args)
    return names


def unresolved_hook_reads(tree: ast.Module) -> set[str]:
    unresolved: set[str] = set()
    scopes = [tree, *(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef))]
    for scope in scopes:
        bound = _bound_overlay_names(scope)
        for node in _own_nodes(scope):
            if not isinstance(node, ast.Attribute) or hasattr(OverlayBase, node.attr):
                continue
            receiver = node.value
            if (isinstance(receiver, ast.Name) and receiver.id in bound) or _call_name(receiver) in _LOADERS:
                unresolved.add(node.attr)
    return unresolved


def test_every_hook_read_off_a_registered_overlay_exists_on_the_overlay_class() -> None:
    unresolved = {
        str(path.relative_to(REPO_ROOT)): names
        for root in (SRC_DIR, REPO_ROOT / "hooks")
        for path, tree in parsed_modules(root)
        if "migrations" not in path.parts and (names := unresolved_hook_reads(tree))
    }

    assert unresolved == {}


def test_a_hook_name_no_class_declares_is_found_in_any_receiver_spelling() -> None:
    source = textwrap.dedent(
        """
        def loop(get_all_overlays, get_overlay, first_offer):
            first = [overlay.never_declared for overlay in get_all_overlays().values()]
            second = get_overlay("x").also_never_declared
            third = [ov.second_never_declared for _, ov in get_all_overlays().items()]
            fourth = first_offer(lambda overlay: overlay.never_declared_in_a_lambda)
            return first, second, third, fourth


        def known(overlay: "OverlayBase"):
            return overlay.get_repos(), overlay.config, overlay.never_declared_on_a_typed_parameter
        """
    )

    assert unresolved_hook_reads(ast.parse(source)) == {
        "never_declared",
        "also_never_declared",
        "second_never_declared",
        "never_declared_in_a_lambda",
        "never_declared_on_a_typed_parameter",
    }

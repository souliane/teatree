"""Only ``tests/_consented_approve.py`` adds, removes or replaces the consented-approve resolver for a test."""

import ast
from pathlib import Path

from tests.conformance._src_tree import python_files

_TESTS = Path(__file__).resolve().parents[1]
_HOME = _TESTS / "_consented_approve.py"
_NAME = "CONSENTED_APPROVE"
_MUTATORS = frozenset({"register", "register_resolver", "unregister"})


def _names_the_resolver(node: ast.AST) -> bool:
    return any(
        (isinstance(child, ast.Name) and child.id == _NAME)
        or (isinstance(child, ast.Attribute) and child.attr == _NAME)
        or (isinstance(child, ast.alias) and child.name == _NAME)
        or (isinstance(child, ast.Constant) and child.value == _NAME.casefold())
        for child in ast.walk(node)
    )


def _is_mutator(node: ast.AST) -> bool:
    return (isinstance(node, ast.Attribute) and node.attr in _MUTATORS) or (
        isinstance(node, ast.Name) and node.id in _MUTATORS
    )


def _touches_the_dict(node: ast.AST) -> bool:
    return (isinstance(node, ast.Attribute) and node.attr == "_REGISTRY") or (
        isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value.endswith("._REGISTRY")
    )


def _mutates_the_resolver(node: ast.AST) -> bool:
    # Also a mutator handed over as an argument: ``addCleanup(unregister, RESOLVER, CONSENTED_APPROVE)``.
    return (
        isinstance(node, ast.Call)
        and (_is_mutator(node.func) or any(map(_is_mutator, node.args)))
        and any(map(_names_the_resolver, node.args))
    )


def changes_the_resolver(path: Path) -> bool:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    return _names_the_resolver(tree) and any(
        _touches_the_dict(node) or _mutates_the_resolver(node) for node in ast.walk(tree)
    )


def test_only_the_helper_changes_the_consented_approve_resolver() -> None:
    assert changes_the_resolver(_HOME), "the scan no longer recognises the helper itself"
    mentions = (path for path in python_files(_TESTS) if b"consented_approve" in path.read_bytes().lower())
    offenders = [str(path.relative_to(_TESTS)) for path in mentions if path != _HOME and changes_the_resolver(path)]
    assert offenders == [], f"route these through tests/_consented_approve.py: {offenders}"

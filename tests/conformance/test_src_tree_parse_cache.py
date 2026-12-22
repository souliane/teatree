"""The shared parse is memoised for the live source tree only; a planted tree is read as it is now."""

import ast
import os
from pathlib import Path
from unittest.mock import patch

import pytest

from tests._factory_owned import core_files
from tests.conformance import _src_tree
from tests.conformance._src_tree import (
    REPO_ROOT,
    SRC_DIR,
    parsed_file,
    parsed_modules,
    relative_modules,
    resolved_modules,
)

_CACHES = frozenset({"cache", "lru_cache"})
_HOME = "_src_tree.py"
_PARSERS = frozenset({"parse", "parsed_file", "parse_file"})
_ENUMERATORS = frozenset({"python_files", "core_files"})
_INVENTORIES = frozenset(
    {
        "every_src_module",
        "iter_all_parsed_modules",
        "iter_parsed_modules",
        "package_modules",
        "parsed_modules",
        "relative_modules",
        "resolved_modules",
        "shipped_modules",
        "src_modules",
    }
)


def _called(call: ast.Call) -> str:
    return ast.unparse(call.func).rsplit(".", 1)[-1]


def _recursive_python_scan(node: ast.AST) -> bool:
    match node:
        case ast.Call(func=ast.Attribute(attr="rglob"), args=[ast.Constant(value="*.py")]):
            return True
        case ast.Call(func=ast.Attribute(attr="glob"), args=[ast.Constant(value=str() as pattern)]):
            return pattern.startswith("**") and pattern.endswith(".py")
    return False


def _enumerates_python_files(node: ast.AST) -> bool:
    return any(
        _recursive_python_scan(call) or (isinstance(call, ast.Call) and _called(call) in _ENUMERATORS)
        for call in ast.walk(node)
    )


def _parses(node: ast.AST | None) -> bool:
    return isinstance(node, ast.Call) and _called(node) in _PARSERS


def _is_pair_with_a_tree(node: ast.AST | None) -> bool:
    return isinstance(node, ast.Tuple) and len(node.elts) == 2 and _parses(node.elts[1])


def _builds_tree_inventory(node: ast.AST) -> bool:
    match node:
        case ast.DictComp(value=value, generators=generators):
            pairs = _parses(value)
        case ast.ListComp(elt=elt, generators=generators) | ast.GeneratorExp(elt=elt, generators=generators):
            pairs = _is_pair_with_a_tree(elt)
        case ast.SetComp(elt=elt, generators=generators):
            pairs = _is_pair_with_a_tree(elt)
        case ast.For(iter=iterated, body=body):
            return _enumerates_python_files(iterated) and any(
                _is_pair_with_a_tree(getattr(inner, "value", None))
                or (
                    isinstance(inner, ast.Call)
                    and _called(inner) == "append"
                    and _is_pair_with_a_tree(next(iter(inner.args), None))
                )
                or (
                    isinstance(inner, ast.Assign)
                    and isinstance(inner.targets[0], ast.Subscript)
                    and _parses(inner.value)
                )
                for statement in body
                for inner in ast.walk(statement)
                if isinstance(inner, ast.Yield | ast.Call | ast.Assign)
            )
        case _:
            return False
    return pairs and any(_enumerates_python_files(generator.iter) for generator in generators)


def _inventory_copy_lines(tree: ast.Module) -> list[int]:
    return sorted(
        node.lineno for node in ast.walk(tree) if _recursive_python_scan(node) or _builds_tree_inventory(node)
    )


def _caches_a_shared_inventory(function: ast.FunctionDef) -> bool:
    if not _is_cached(function) or len(function.body) != 1 or not isinstance(function.body[0], ast.Return):
        return False
    value = function.body[0].value
    if isinstance(value, ast.Call) and _called(value) in {"tuple", "list", "dict"} and len(value.args) == 1:
        value = value.args[0]
    if isinstance(value, ast.GeneratorExp | ast.ListComp) and len(value.generators) == 1:
        value = value.generators[0].iter if not value.generators[0].ifs else value
    return isinstance(value, ast.Call) and _called(value) in _INVENTORIES


def _is_cached(function: ast.FunctionDef) -> bool:
    return any(
        ast.unparse(decorator).split("(")[0].rsplit(".", 1)[-1] in _CACHES for decorator in function.decorator_list
    )


def _keeps_its_own_trees(function: ast.FunctionDef) -> bool:
    """A cached function that returns parsed trees and parses them itself holds a second copy of them for its worker."""
    returns_trees = function.returns is not None and "ast." in ast.unparse(function.returns)
    return (
        returns_trees
        and _is_cached(function)
        and any(isinstance(node, ast.Call) and ast.unparse(node.func) == "ast.parse" for node in ast.walk(function))
    )


def _private_tree_caches(tree: ast.Module) -> list[str]:
    functions = (node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef))
    return [
        function.name
        for function in functions
        if _keeps_its_own_trees(function) or _caches_a_shared_inventory(function)
    ]


def _assigned_names(root: Path) -> list[str]:
    return [
        target.id
        for _, tree in parsed_modules(root)
        for node in ast.walk(tree)
        if isinstance(node, ast.Assign)
        for target in node.targets
        if isinstance(target, ast.Name)
    ]


def test_a_planted_tree_rewritten_at_the_same_path_is_parsed_again(tmp_path: Path) -> None:
    planted = tmp_path / "planted.py"
    planted.write_text("first = 1\n", encoding="utf-8")
    assert _assigned_names(tmp_path) == ["first"]

    planted.write_text("second = 2\n", encoding="utf-8")

    assert _assigned_names(tmp_path) == ["second"]


def test_the_live_source_tree_is_parsed_once_per_process() -> None:
    assert parsed_modules(SRC_DIR) is parsed_modules(SRC_DIR)

    one = SRC_DIR / "__init__.py"
    assert parsed_file(one) is parsed_file(one)
    assert any(tree is parsed_file(path) for path, tree in parsed_modules(SRC_DIR) if path == one)

    tree = parsed_file(one)
    with patch.object(ast, "walk", wraps=ast.walk) as walks:
        assert not _src_tree.calls(tree, "no_such_call")
        assert not _src_tree.spells(tree, "no such literal")
        assert walks.call_count <= 1


def test_the_tests_tree_is_parsed_afresh_and_never_kept() -> None:
    tests_dir = REPO_ROOT / "tests" / "conformance"
    one = tests_dir / "__init__.py"

    assert parsed_file(one) is not parsed_file(one)
    assert parsed_modules(tests_dir) is not parsed_modules(tests_dir)
    assert resolved_modules(tests_dir) is not resolved_modules(tests_dir)


def test_no_test_keeps_its_own_cache_of_parsed_trees() -> None:
    # Each such cache held a copy of the whole tree until its worker exited, which ran a CI shard out of memory.
    private_caches = {}
    inventory_copies = []
    for path in _src_tree.python_files(REPO_ROOT / "tests"):
        if path.name == _HOME:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        relative = path.relative_to(REPO_ROOT)
        if names := _private_tree_caches(tree):
            private_caches[relative] = names
        if path.parent == REPO_ROOT / "tests" / "conformance":
            inventory_copies.extend(f"{relative}:{line}" for line in _inventory_copy_lines(tree))

    assert private_caches == {}
    assert inventory_copies == [], "\n".join(inventory_copies)


def test_a_cached_parser_of_trees_is_seen_and_a_cache_of_what_was_read_from_them_is_not() -> None:
    retaining = "@cache\ndef _trees() -> tuple[ast.Module, ...]:\n    return (ast.parse(''),)\n"
    derived = "@functools.cache\ndef _names() -> frozenset[str]:\n    return frozenset(ast.parse('').body)\n"
    shared = "@cache\ndef _trees() -> tuple[ast.Module, ...]:\n    return (parsed_file(HOME),)\n"

    copied_view = "@cache\ndef _trees(root: Path) -> tuple[tuple[Path, ast.Module], ...]:\n" + (
        "    return tuple((path.resolve(), tree) for path, tree in iter_all_parsed_modules(root))\n"
    )
    wrapped_view = "@cache\ndef _modules() -> dict[str, ast.Module]:\n    return relative_modules(SRC_DIR)\n"
    filtered_view = "@cache\ndef _modules() -> tuple[ast.Module, ...]:\n" + (
        "    return tuple(tree for path, tree in iter_all_parsed_modules(root) if path.name != HOME)\n"
    )

    assert _private_tree_caches(ast.parse(retaining)) == ["_trees"]
    assert _private_tree_caches(ast.parse(derived)) == []
    assert _private_tree_caches(ast.parse(shared)) == []
    assert _private_tree_caches(ast.parse(copied_view)) == ["_trees"]
    assert _private_tree_caches(ast.parse(wrapped_view)) == ["_modules"]
    assert _private_tree_caches(ast.parse(filtered_view)) == []
    assert _inventory_copy_lines(ast.parse("trees = {path: parsed_file(path) for path in python_files(root)}")) == [1]
    assert _inventory_copy_lines(
        ast.parse("trees = tuple((path, _src_tree.parsed_file(path)) for path in python_files(root))")
    ) == [1]
    assert _inventory_copy_lines(ast.parse("trees = relative_modules(root)")) == []
    assert _inventory_copy_lines(ast.parse('names = [path.name for path in sorted(root.rglob("*.py"))]')) == [1]
    assert _inventory_copy_lines(ast.parse('names = [path.name for path in root.glob("**/*.py")]')) == [1]
    assert _inventory_copy_lines(ast.parse('names = [path.name for path in root.glob("*.py")]')) == []
    looped = "def _modules(root):\n    for path in python_files(root):\n        yield str(path), parsed_file(path)\n"
    appended = "found = []\nfor path in core_files(root):\n    found.append((path, parsed_file(path)))\n"
    keyed = "trees = {}\nfor path in python_files(root):\n    trees[path] = parse_file(path)\n"
    checked = "for path in python_files(root):\n    assert not calls(parsed_file(path), 'x')\n"
    assert _inventory_copy_lines(ast.parse(looped)) == [2]
    assert _inventory_copy_lines(ast.parse(appended)) == [2]
    assert _inventory_copy_lines(ast.parse(keyed)) == [2]
    assert _inventory_copy_lines(ast.parse(checked)) == []


def test_a_missing_scan_root_cannot_report_an_empty_inventory(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        relative_modules(tmp_path / "missing")
    with pytest.raises(FileNotFoundError):
        core_files(tmp_path / "missing")
    assert core_files(tmp_path / "missing", "*/references/*.md") == []


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read directories regardless of their mode")
@pytest.mark.parametrize("nested", [False, True])
def test_an_unreadable_directory_cannot_report_an_empty_inventory(tmp_path: Path, *, nested: bool) -> None:
    blocked = tmp_path / "blocked"
    blocked.mkdir()
    (blocked / "present.py").write_text("marker = 'present'\n", encoding="utf-8")
    blocked.chmod(0)

    try:
        with pytest.raises(PermissionError):
            relative_modules(tmp_path if nested else blocked)
    finally:
        blocked.chmod(0o700)


def test_indexed_and_streamed_trees_use_one_extractor_per_predicate() -> None:
    source = Path(_src_tree.__file__).read_text(encoding="utf-8")
    tests_of_node_kind = [
        ast.unparse(node.args[1])
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Call) and ast.unparse(node.func) == "isinstance" and len(node.args) == 2
    ]

    assert tests_of_node_kind.count("ast.Constant") == tests_of_node_kind.count("ast.Call") == 1


def test_indexed_and_streamed_trees_have_the_same_literals_and_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = "direct('string fragment'); obj.member(b'bytes only'); (factories[0])()\n"
    path = tmp_path / "planted.py"
    path.write_text(source, encoding="utf-8")
    streamed = parsed_file(path)
    monkeypatch.setattr(_src_tree, "REPO_ROOT", tmp_path)
    indexed = parsed_file(path)
    assert indexed is not streamed

    for tree in (indexed, streamed):
        assert _src_tree.spells(tree, "fragment")
        assert not _src_tree.spells(tree, "bytes only")
        assert _src_tree.calls(tree, "direct")
        assert _src_tree.calls(tree, "member")
        assert not _src_tree.calls(tree, "factories")

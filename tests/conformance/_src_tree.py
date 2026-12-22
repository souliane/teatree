"""Read-only CPython trees and breadth-first node indexes for conformance rules."""

import ast
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from functools import cache, cached_property
from importlib.util import resolve_name
from pathlib import Path

from tests._factory_owned import core_files, python_files

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src" / "teatree"
_TESTS_DIR = REPO_ROOT / "tests"


def _string_literals(nodes: Iterable[ast.AST]) -> Iterator[str]:
    for node in nodes:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            yield node.value


def _call_names(nodes: Iterable[ast.AST]) -> Iterator[str]:
    for node in nodes:
        if isinstance(node, ast.Call) and isinstance(func := node.func, ast.Name | ast.Attribute):
            yield func.id if isinstance(func, ast.Name) else func.attr


@dataclass
class _ModuleIndex:
    tree: ast.Module

    @cached_property
    def nodes(self) -> tuple[ast.AST, ...]:
        return tuple(ast.walk(self.tree))

    @cached_property
    def strings(self) -> tuple[str, ...]:
        return tuple(_string_literals(self.nodes))

    @cached_property
    def called(self) -> frozenset[str]:
        return frozenset(_call_names(self.nodes))


_indexes: dict[ast.Module, _ModuleIndex] = {}


def import_targets(node: ast.Import | ast.ImportFrom, *, package: str) -> tuple[str, ...]:
    if isinstance(node, ast.Import):
        return tuple(name.name for name in node.names)
    module = resolve_name("." * node.level + (node.module or ""), package)
    return tuple(f"{module}.{name.name}" for name in node.names)


def parse_file(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


@cache
def _parsed_repository_file(path: Path) -> ast.Module:
    tree = parse_file(path)
    _indexes[tree] = _ModuleIndex(tree)
    return tree


def _kept(path: Path) -> bool:
    # The tests tree is larger than the source tree; keeping both took a CI worker past its memory limit.
    return path.is_relative_to(REPO_ROOT) and not (path.is_relative_to(_TESTS_DIR) or _TESTS_DIR.is_relative_to(path))


def parsed_file(path: Path) -> ast.Module:
    """*path*'s AST, parsed once per process for a shipped repository file and shared, so nothing may change it."""
    return _parsed_repository_file(path) if _kept(path) else parse_file(path)


def iter_all_parsed_modules(root: Path) -> Iterator[tuple[Path, ast.Module]]:
    for path in python_files(root):
        yield path, parsed_file(path)


def relative_modules(root: Path) -> dict[str, ast.Module]:
    return {str(path.relative_to(root)): tree for path, tree in iter_all_parsed_modules(root)}


@cache
def package_modules() -> dict[str, ast.Module]:
    """Every ``*.py`` under ``src/teatree`` keyed by its path inside the package, the factory-owned modules included."""
    return relative_modules(SRC_DIR)


def resolved_modules(root: Path) -> tuple[tuple[Path, ast.Module], ...]:
    """Every ``*.py`` under *root* by resolved path, factory-owned included: once per process for this repository."""
    if _kept(root):
        return _resolved_repository_modules(root)
    return tuple(_resolved(root))


@cache
def _resolved_repository_modules(root: Path) -> tuple[tuple[Path, ast.Module], ...]:
    return tuple(_resolved(root))


def _resolved(root: Path) -> Iterator[tuple[Path, ast.Module]]:
    return ((path.resolve(), tree) for path, tree in iter_all_parsed_modules(root))


def walk_nodes(tree: ast.AST) -> Iterator[ast.AST]:
    if isinstance(tree, ast.Module) and (index := _indexes.get(tree)) is not None:
        return iter(index.nodes)
    return ast.walk(tree)


def iter_parsed_modules(root: Path) -> Iterator[tuple[Path, ast.Module]]:
    """Every core ``*.py`` under *root* as ``(path, parsed AST)``, one at a time."""
    for path in core_files(root):
        yield path, parsed_file(path)


def parsed_modules(root: Path) -> tuple[tuple[Path, ast.Module], ...]:
    """Every ``*.py`` under *root* as ``(path, parsed AST)``: once per process for the repository's own tree."""
    # A planted tmp tree is parsed afresh: pytest reuses a passed test's tmp_path name, so a cache serves stale files.
    if _kept(root):
        return _parsed_repository_modules(root)
    return tuple(iter_parsed_modules(root))


@cache
def _parsed_repository_modules(root: Path) -> tuple[tuple[Path, ast.Module], ...]:
    return tuple((path, parsed_file(path)) for path in core_files(root))


SHIPPED_ROOTS = (SRC_DIR, REPO_ROOT / "hooks", REPO_ROOT / "scripts", REPO_ROOT / "e2e")


def modules_without_migrations(*roots: Path) -> Iterator[tuple[Path, ast.Module]]:
    for root in roots:
        for path in python_files(root):
            if "migrations" not in path.parts:
                yield path, parsed_file(path)


def shipped_modules() -> list[tuple[Path, ast.Module]]:
    """Every ``*.py`` teatree runs outside its tests, migrations excluded."""
    return list(modules_without_migrations(*SHIPPED_ROOTS))


def src_modules() -> tuple[tuple[Path, ast.Module], ...]:
    """The memoised parse of the whole ``src/teatree`` package."""
    return parsed_modules(SRC_DIR)


@cache
def every_src_module() -> tuple[tuple[str, ast.Module], ...]:
    """Every ``*.py`` under ``src/`` as ``(path relative to src, parsed AST)``, the factory-owned modules included."""
    return tuple(relative_modules(REPO_ROOT / "src").items())


def spells(tree: ast.Module, fragment: str) -> bool:
    index = _indexes.get(tree)
    values = index.strings if index else _string_literals(ast.walk(tree))
    return any(fragment in value for value in values)


def calls(tree: ast.Module, name: str) -> bool:
    index = _indexes.get(tree)
    return name in (index.called if index else _call_names(ast.walk(tree)))


def defines(tree: ast.Module, name: str) -> bool:
    """A module-level ``def name``; a helper nested in another function is a different concept."""
    return any(isinstance(node, ast.FunctionDef) and node.name == name for node in tree.body)


def spelling_sites(fragment: str) -> list[str]:
    return [path for path, tree in every_src_module() if spells(tree, fragment)]


def calling_sites(name: str) -> list[str]:
    return [path for path, tree in every_src_module() if calls(tree, name)]


def defining_sites(name: str) -> list[str]:
    return [path for path, tree in every_src_module() if defines(tree, name)]

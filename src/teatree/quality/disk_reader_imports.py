"""Follow disk-reading test helpers to their pytest consumers, including re-exports."""

import ast
import re
from collections import defaultdict
from collections.abc import Callable, Iterator
from pathlib import Path

_IMPORT = re.compile(r"^[ \t]*(?:from\s+[\w.]+\s+import\s+|import\s+)(?:\([^)]*\)|[^\n]+)", re.MULTILINE)


def _defined_names(statement: ast.stmt, nodes: list[ast.AST]) -> set[str]:
    if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return {statement.name}
    names = {node.id for node in nodes if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store)}
    if any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in {"open", "read_bytes", "read_text", "iterdir", "glob", "rglob"}
        for node in nodes
    ):
        names.add("*")
    return names


def _exports(source: str, matches: Callable[[str], bool], seeds: set[str]) -> set[str]:
    """Find helper names defined by a matched path expression or an affected import."""
    affected = set(seeds)
    uses: list[tuple[set[str], set[str]]] = []
    lines = source.splitlines(keepends=True)
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return {"*"}
    for statement in tree.body:
        nodes = list(ast.walk(statement))
        defines = _defined_names(statement, nodes)
        if matches("".join(lines[statement.lineno - 1 : statement.end_lineno])):
            affected.update(defines or {"*"})
        uses.append((defines, {node.id for node in nodes if isinstance(node, ast.Name)}))
    while additions := {name for defines, reads in uses if reads & affected for name in defines - affected}:
        affected.update(additions)
    return affected


def _bindings(path: Path, source: str) -> Iterator[tuple[str, str, str]]:
    """Yield the imported module, imported member and local binding for each test-side import."""
    for match in _IMPORT.finditer(source):
        try:
            statement = ast.parse(match.group().strip()).body[0]
        except SyntaxError:
            continue
        if isinstance(statement, ast.Import):
            for alias in statement.names:
                yield alias.name, "*", alias.asname or alias.name.split(".")[0]
        elif isinstance(statement, ast.ImportFrom):
            parent = path.parent.parts[: len(path.parent.parts) + 1 - statement.level] if statement.level else ()
            origin = ".".join(filter(None, (*parent, statement.module)))
            for alias in statement.names:
                local = alias.asname or alias.name
                yield origin, alias.name, local
                yield f"{origin}.{alias.name}", "*", local


def consumer_paths(sources: dict[Path, str], readers: set[Path], matches: Callable[[str], bool]) -> tuple[str, ...]:
    helpers = {
        (".".join(path.parent.parts) if path.stem == "__init__" else ".".join(path.with_suffix("").parts)): path
        for path in sources
        if path.name != "conftest.py" and not path.name.startswith("test_")
    }
    pending = {name: _exports(sources[path], matches, set()) for name, path in helpers.items() if path in readers}
    if pending:
        _include_importers(sources, readers, helpers, pending)
    return tuple(sorted({(path.parent if path.name == "conftest.py" else path).as_posix() for path in readers}))


def _include_importers(
    sources: dict[Path, str], readers: set[Path], helpers: dict[str, Path], pending: dict[str, set[str]]
) -> None:
    users: dict[str, list[tuple[Path, str, str]]] = defaultdict(list)
    for path, source in sources.items():
        for module, member, local in _bindings(path, source):
            if module in helpers:
                users[module].append((path, member, local))
    modules = {path: name for name, path in helpers.items()}
    seen: dict[str, set[str]] = defaultdict(set)
    while pending:
        module, names = pending.popitem()
        fresh = names - seen[module]
        if not fresh:
            continue
        seen[module].update(fresh)
        for path, member, local in users[module]:
            if "*" in fresh or member == "*" or member in fresh:
                readers.add(path)
                if path in modules:
                    pending.setdefault(modules[path], set()).update(_exports(sources[path], lambda _: False, {local}))

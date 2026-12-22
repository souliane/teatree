"""Find source references through names spelled locally or in explicit imports."""

import ast
from collections import defaultdict
from collections.abc import Collection, Container, Iterable, Iterator
from dataclasses import dataclass, replace
from importlib.util import resolve_name
from itertools import chain
from pathlib import Path

from tests.conformance._src_tree import iter_all_parsed_modules

ACCOUNT_NAMESPACE = "teatree.deployment_mode"
ACCOUNT_SELECTOR = f"{ACCOUNT_NAMESPACE}.commit_account"
type Exports = dict[str, dict[str, set[str]]]


def source_module(relative: Path) -> str:
    return relative.with_suffix("").as_posix().removeprefix("src/").replace("/", ".")


def source_trees(root: Path) -> Iterator[tuple[Path, ast.Module]]:
    for directory in ("src", "hooks", "scripts"):
        for path, tree in iter_all_parsed_modules(root / directory):
            yield path.relative_to(root), tree


@dataclass(frozen=True, slots=True)
class Reference:
    path: str
    node: ast.Name | ast.Attribute | ast.Global | ast.Nonlocal | ast.alias
    parent: ast.AST
    reexported: bool = False

    @property
    def call(self) -> ast.Call | None:
        if isinstance(self.parent, ast.Call) and self.parent.func is self.node:
            return self.parent
        return None

    def indirect_use(self, readers: Container[str], namespaces: Collection[str]) -> bool:
        if self.path in readers:
            if self.reexported:
                return True
            return self.node.asname is not None if isinstance(self.node, ast.alias) else self.call is None
        return self.namespace_as_value(namespaces) or (self.path.endswith(".*") and self.path[:-2] in namespaces)

    def namespace_as_value(self, namespaces: Collection[str]) -> bool:
        as_value = (
            isinstance(self.node, ast.Global | ast.Nonlocal)
            or (self.reexported and isinstance(self.node, ast.alias))
            or (
                isinstance(self.node, ast.Name | ast.Attribute)
                and isinstance(self.node.ctx, ast.Load)
                and not isinstance(self.parent, ast.Attribute)
            )
        )
        return as_value and any(home == self.path or home.startswith(f"{self.path}.") for home in namespaces)


def _paths(node: ast.expr, imports: dict[str, set[str]], module: str) -> set[str]:
    if isinstance(node, ast.Name):
        return imports.get(node.id, {f"{module}.{node.id}"})
    if isinstance(node, ast.Attribute):
        return {f"{parent}.{node.attr}" for parent in _paths(node.value, imports, module)}
    return set()


def _imports(node: ast.Import | ast.ImportFrom, module: str) -> Iterator[tuple[ast.alias, str, str, str]]:
    package = module.rpartition(".")[0]
    source = resolve_name("." * node.level + (node.module or ""), package) if isinstance(node, ast.ImportFrom) else ""
    for alias in node.names:
        path = f"{source}.{alias.name}" if source else alias.name
        local = alias.name if source else path.partition(".")[0]
        yield alias, path, alias.asname or local, path if source or alias.asname else local


def _namespace_nodes(tree: ast.Module, home: str) -> Iterator[tuple[ast.AST, str | None]]:
    pending: list[tuple[ast.AST, str | None]] = [(tree, home)]
    while pending:
        node, namespace = pending.pop()
        yield node, namespace
        if isinstance(node, ast.ClassDef):
            namespace = f"{namespace or home}.{node.name}"
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            namespace = None
        pending.extend((child, namespace) for child in ast.iter_child_nodes(node))


def _record_exports(exports: Exports, tree: ast.Module, module: str) -> None:
    for node, namespace in _namespace_nodes(tree, module.removesuffix(".__init__")):
        if namespace is None or not isinstance(node, ast.Import | ast.ImportFrom):
            continue
        for _, _, local, target in _imports(node, module):
            if target != f"{namespace}.{local}":
                exports.setdefault(namespace, {}).setdefault(local, set()).add(target)


def exported_imports(trees: Iterable[tuple[Path, ast.Module]]) -> Exports:
    exports: Exports = {}
    for path, tree in trees:
        _record_exports(exports, tree, source_module(path))
    return exports


def _expanded_paths(path: str, exports: Exports, followed: frozenset[str] = frozenset()) -> set[str]:
    package, _, name = path.rpartition(".")
    paths = {path}
    if package:
        for parent in _expanded_paths(package, exports, followed):
            bound = f"{parent}.{name}"
            paths.add(bound)
            if bound not in followed:
                bindings = exports.get(parent, {})
                targets = chain.from_iterable(bindings.values()) if name == "*" else bindings.get(name, ())
                for target in targets:
                    paths.update(_expanded_paths(target, exports, followed | {bound}))
    return paths


def _local_references(tree: ast.Module, module: str) -> Iterator[Reference]:
    parents = {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}
    imports: defaultdict[str, set[str]] = defaultdict(set)
    home = module.removesuffix(".__init__")
    for node, namespace in _namespace_nodes(tree, home):
        if isinstance(node, ast.Import | ast.ImportFrom):
            class_member = namespace is not None and namespace != home
            for alias, path, local, target in _imports(node, module):
                imports[local].add(target)
                yield Reference(path, alias, node, reexported=class_member)
        elif isinstance(node, ast.ClassDef) or (
            namespace == home and isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
        ):
            imports[node.name].add(f"{namespace or home}.{node.name}")
        elif namespace == home and isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            imports[node.id].add(f"{home}.{node.id}")

    for node, parent in parents.items():
        if isinstance(node, ast.Attribute) or (isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Store)):
            paths = _paths(node, imports, home)
        elif isinstance(node, ast.Global | ast.Nonlocal):
            paths = {path for name in node.names for path in imports.get(name, {f"{home}.{name}"})}
        else:
            continue
        yield from (Reference(path, node, parent) for path in paths)


def references(tree: ast.Module, module: str, exports: Exports | None = None) -> Iterator[Reference]:
    if exports is None:
        exports = {}
        _record_exports(exports, tree, module)
    expanded: dict[str, set[str]] = {}
    for ref in _local_references(tree, module):
        yield ref
        if exports:
            if ref.path not in expanded:
                expanded[ref.path] = _expanded_paths(ref.path, exports) - {ref.path}
            for path in expanded[ref.path]:
                yield replace(ref, path=path, reexported=True)

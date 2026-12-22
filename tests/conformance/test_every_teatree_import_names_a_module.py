"""Every ``teatree`` import under ``src/teatree`` names a module of the tree, and every imported name exists there.

A module that is removed or moved leaves its importers behind; nothing else fails until the importer is loaded. This
walk resolves each absolute ``teatree.*`` import statically: the module (a ``.py`` file or a package) must exist, and
each name of a ``from`` import must be a submodule or a name the module binds at its top level.
"""

import ast
from functools import cache
from pathlib import Path

from tests.conformance._src_tree import REPO_ROOT, parsed_file, python_files, walk_nodes

SRC_ROOT = REPO_ROOT / "src"


@cache
def _module_file(dotted: str) -> Path | None:
    base = SRC_ROOT.joinpath(*dotted.split("."))
    for candidate in (base.with_suffix(".py"), base / "__init__.py"):
        if candidate.is_file():
            return candidate
    return base if base.is_dir() else None


def _top_level_names(body: list[ast.stmt]) -> tuple[set[str], bool]:
    names: set[str] = set()
    open_ended = False
    for node in body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
            open_ended |= node.name == "__getattr__" and not isinstance(node, ast.ClassDef)
        elif isinstance(node, ast.Assign):
            names.update(n.id for target in node.targets for n in ast.walk(target) if isinstance(n, ast.Name))
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign)) and isinstance(node.target, ast.Name):
            names.add(node.target.id)
        elif isinstance(node, ast.TypeAlias):
            names.add(node.name.id)
        elif isinstance(node, ast.Import):
            names.update(alias.asname or alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            open_ended |= any(alias.name == "*" for alias in node.names)
            names.update(alias.asname or alias.name for alias in node.names)
        elif isinstance(node, (ast.If, ast.Try, ast.With, ast.For, ast.While)):
            nested = [*node.body, *getattr(node, "orelse", []), *getattr(node, "finalbody", [])]
            nested += [stmt for handler in getattr(node, "handlers", []) for stmt in handler.body]
            inner, inner_open = _top_level_names(nested)
            names |= inner
            open_ended |= inner_open
    return names, open_ended


@cache
def _module_names(module: Path) -> tuple[set[str], bool]:
    return _top_level_names(parsed_file(module).body)


def _broken_imports() -> list[str]:
    broken: list[str] = []
    for path in python_files(SRC_ROOT / "teatree"):
        relative = path.relative_to(REPO_ROOT)
        for node in walk_nodes(parsed_file(path)):
            if not isinstance(node, ast.Import | ast.ImportFrom):
                continue
            where = f"{relative}:{node.lineno}"
            if isinstance(node, ast.Import):
                broken += [
                    f"{where} import {alias.name}"
                    for alias in node.names
                    if alias.name.split(".")[0] == "teatree" and _module_file(alias.name) is None
                ]
            elif node.level == 0 and (node.module or "").split(".")[0] == "teatree":
                module = _module_file(node.module or "")
                if module is None:
                    broken.append(f"{where} from {node.module}")
                    continue
                if module.is_dir():
                    names, open_ended = set(), False
                else:
                    names, open_ended = _module_names(module)
                broken += [
                    f"{where} from {node.module} import {alias.name}"
                    for alias in node.names
                    if not open_ended
                    and alias.name != "*"
                    and alias.name not in names
                    and _module_file(f"{node.module}.{alias.name}") is None
                ]
    return broken


def test_every_teatree_import_names_an_existing_module_and_name() -> None:
    assert _broken_imports() == []


def _submodules(package_dir: Path) -> set[str]:
    return {path.stem for path in package_dir.glob("*.py") if path.stem != "__init__"} | {
        path.name for path in package_dir.iterdir() if (path / "__init__.py").is_file()
    }


def _bindings_from_elsewhere(init: Path, package: str) -> list[tuple[str, str]]:
    bindings: list[tuple[str, str]] = []
    for node in parsed_file(init).body:
        if isinstance(node, ast.ImportFrom) and node.level == 0:
            bindings += [
                (alias.asname or alias.name, f"{node.module}.{alias.name}") for alias in node.names if alias.name != "*"
            ]
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bindings.append((node.name, f"{package}.{node.name}()"))
    return [
        (name, source)
        for name, source in bindings
        if source != f"{package}.{name}" and not source.startswith(f"{package}.{name}.")
    ]


def _names_a_later_submodule_import_replaces() -> list[str]:
    replaced: list[str] = []
    for init in sorted((SRC_ROOT / "teatree").rglob("__init__.py")):
        package = ".".join(init.parent.relative_to(SRC_ROOT).parts)
        submodules = _submodules(init.parent)
        replaced += [
            f"{init.relative_to(REPO_ROOT)}: {name} (bound from {source})"
            for name, source in _bindings_from_elsewhere(init, package)
            if name in submodules
        ]
    return replaced


def test_no_package_binds_a_name_that_a_later_import_of_its_submodule_replaces() -> None:
    assert _names_a_later_submodule_import_replaces() == []

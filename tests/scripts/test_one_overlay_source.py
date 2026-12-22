"""The overlay is read from ONE place: the installed ``teatree.overlays`` entry point.

A second reader of the group, or a class path imported from a registry row, is a second
discovery path: the two drift, so the tests below fail on any new one.
"""

import ast
import importlib.util
from pathlib import Path

import teatree

ENTRY_POINT_GROUP = "teatree.overlays"
DISCOVERY_HOME = Path("config") / "discovery.py"
CLASS_PATH_LOADERS = (Path("core") / "overlay_loader.py", DISCOVERY_HOME)


def _source_files(package: object) -> list[Path]:
    root = Path(package.__file__).parent  # ty: ignore[invalid-argument-type]
    return sorted(root.rglob("*.py"))


def _group_readers(path: Path) -> list[int]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    docstrings = {id(node.value) for node in ast.walk(tree) if isinstance(node, ast.Expr)}
    return [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and node.value == ENTRY_POINT_GROUP and id(node) not in docstrings
    ]


def test_only_the_discovery_home_names_the_overlay_entry_point_group() -> None:
    core_root = Path(teatree.__file__).parent
    offenders = [
        f"{path}:{line}"
        for path in _source_files(teatree)
        if path != core_root / DISCOVERY_HOME
        for line in _group_readers(path)
    ]
    assert offenders == []


def test_no_overlay_class_is_imported_from_a_registry_row() -> None:
    core_root = Path(teatree.__file__).parent
    importers = [
        f"{core_root / path}:{node.lineno}"
        for path in CLASS_PATH_LOADERS
        for node in ast.walk(ast.parse((core_root / path).read_text(encoding="utf-8")))
        if isinstance(node, ast.Attribute) and node.attr == "import_module"
    ]
    assert importers == []


def test_the_loader_never_reads_the_overlays_registry() -> None:
    loader = Path(teatree.__file__).parent / "core" / "overlay_loader.py"
    readers = [
        node.lineno
        for node in ast.walk(ast.parse(loader.read_text(encoding="utf-8")))
        if (isinstance(node, ast.Name) and node.id == "load_config")
        or (isinstance(node, ast.Attribute) and node.attr == "load_config")
        or (isinstance(node, ast.alias) and node.name == "load_config")
    ]
    assert readers == []


def test_there_is_no_second_backend_registry_for_overlays_without_an_entry_point() -> None:
    assert importlib.util.find_spec("teatree.core.toml_backends") is None


def test_no_overlay_is_hidden_or_added_by_a_flag_in_its_registry_row() -> None:
    flag_readers = {"retired_overlay_names", "is_retired_overlay_entry", "without_retired_overlays", "include_retired"}
    readers = [
        f"{path}:{node.lineno}"
        for path in _source_files(teatree)
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if (isinstance(node, ast.Name) and node.id in flag_readers)
        or (isinstance(node, ast.Attribute) and node.attr in flag_readers)
        or (isinstance(node, ast.keyword) and node.arg in flag_readers)
        or (isinstance(node, ast.FunctionDef) and node.name in flag_readers)
        or (isinstance(node, ast.alias) and node.name in flag_readers)
    ]
    assert readers == []

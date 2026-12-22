"""The control database URL has one home: its names, its reader and the ``DATABASES`` built from it."""

import ast
from pathlib import Path

from teatree.config.control_database import MOUNTED_URL_ID, URL_SETTING
from tests.conformance._src_tree import parsed_file, python_files, shipped_modules, walk_nodes

_REPO = Path(__file__).resolve().parents[2]
_SRC = _REPO / "src" / "teatree"
HOME = _SRC / "config" / "control_database.py"
SETTINGS = _SRC / "settings.py"


def _relative(path: Path) -> str:
    return str(path.relative_to(_REPO))


def _names_the_url_setting(node: ast.AST) -> bool:
    match node:
        case ast.Name(id="URL_SETTING") | ast.Attribute(attr="URL_SETTING"):
            return True
        case ast.Constant(value=str() as value):
            return value == URL_SETTING
    return False


def test_the_url_names_are_spelled_only_in_their_home() -> None:
    spelled = {
        f"{_relative(path)}:{node.lineno}"
        for path, tree in shipped_modules()
        if path != HOME
        for node in walk_nodes(tree)
        if isinstance(node, ast.Constant) and node.value in {URL_SETTING, MOUNTED_URL_ID}
    }

    assert spelled == set()


def test_only_the_home_reads_the_url_from_an_environment() -> None:
    reads = {
        f"{_relative(path)}:{node.lineno}"
        for path, tree in shipped_modules()
        if path != HOME
        for node in walk_nodes(tree)
        if (isinstance(node, ast.Subscript) and _names_the_url_setting(node.slice))
        or (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in {"get", "getenv", "pop"}
            and node.args
            and _names_the_url_setting(node.args[0])
        )
    }

    assert reads == set()


def test_only_the_project_settings_build_databases_and_from_the_one_url() -> None:
    builders = {
        _relative(path): isinstance(node.value, ast.Call) and getattr(node.value.func, "id", "") == "databases"
        for path, tree in shipped_modules()
        if path.is_relative_to(_SRC)
        for node in walk_nodes(tree)
        if isinstance(node, ast.Assign) and any(getattr(target, "id", "") == "DATABASES" for target in node.targets)
    }

    assert builders == {_relative(SETTINGS): True}


def _builds_a_url_from_connection_settings(node: ast.AST) -> bool:
    match node:
        case ast.JoinedStr(values=[ast.Constant(value=str() as scheme), *_]) if scheme.startswith("postgresql://"):
            return any(
                isinstance(part, ast.Subscript) and isinstance(part.slice, ast.Constant) and part.slice.value == "HOST"
                for part in ast.walk(node)
            )
    return False


def test_tests_build_a_url_from_connection_settings_only_in_their_helper() -> None:
    helper = _REPO / "tests" / "_database_url.py"
    builders = {
        f"{_relative(path)}:{node.lineno}"
        for path in python_files(_REPO / "tests")
        if path != helper
        for node in walk_nodes(parsed_file(path))
        if _builds_a_url_from_connection_settings(node)
    }

    assert builders == set(), "build the URL with tests._database_url.database_url_of"

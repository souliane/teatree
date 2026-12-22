"""The settings through which a process finds the control database are listed together in one home only."""

import ast
from pathlib import Path

import pytest

from teatree.config.control_database import REACH_SETTINGS, URL_SETTING
from teatree.utils.mounted_secrets import MOUNT_DIR_SETTING
from tests.conformance._src_tree import python_files

_SRC = Path(__file__).resolve().parents[2] / "src"
_HOME = "teatree/config/control_database.py"
_URL = frozenset({"URL_SETTING", URL_SETTING})
_MOUNT = frozenset({"MOUNT_DIR_SETTING", MOUNT_DIR_SETTING})


def _word(node: ast.expr) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _reach_lists(tree: ast.Module) -> int:
    return sum(
        1
        for node in ast.walk(tree)
        if isinstance(node, ast.List | ast.Tuple | ast.Set)
        and (words := {_word(element) for element in node.elts}) & _URL
        and words & _MOUNT
    )


def test_the_home_lists_the_url_and_the_secret_directory() -> None:
    assert set(REACH_SETTINGS) == {URL_SETTING, MOUNT_DIR_SETTING}


def test_no_module_but_the_home_lists_the_url_and_the_secret_directory_together() -> None:
    listed = {
        path.relative_to(_SRC).as_posix()
        for path in python_files(_SRC)
        if _reach_lists(ast.parse(path.read_text(encoding="utf-8")))
    }

    assert listed == {_HOME}


@pytest.mark.parametrize(
    ("source", "count"),
    [
        ("NAMES = (URL_SETTING, MOUNT_DIR_SETTING)\n", 1),
        ('for name in [control_database.URL_SETTING, "FACTORY_SECRET_DIR", "DATABASE_URL"]: pass\n', 1),
        ('UNSET = {"FACTORY_CONTROL_DB_URL", "FACTORY_SECRET_DIR"}\n', 1),
        ("UNSET = frozenset({*REACH_SETTINGS, ROLE_SETTING})\n", 0),
        ('NAMES = (URL_SETTING, "DATABASE_URL")\n', 0),
    ],
    ids=["names", "attribute-and-text", "a-set", "through-the-home", "url-alone"],
)
def test_the_walk_counts_a_list_naming_both(source: str, count: int) -> None:
    assert _reach_lists(ast.parse(source)) == count

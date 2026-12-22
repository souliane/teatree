"""The defaults of the instance suite have one home."""

import ast
from pathlib import Path

from tests import _moved_suite

REPO_ROOT = Path(__file__).resolve().parents[2]
MOVED_SUITE_HOMES = (REPO_ROOT / "tests" / "_moved_suite.py", REPO_ROOT / "tests" / "teatree_box_probe" / "conftest.py")


def _fixtures(path: Path) -> set[str]:
    names = set()
    for node in ast.parse(path.read_text(encoding="utf-8")).body:
        if isinstance(node, ast.FunctionDef) and any("fixture" in ast.unparse(d) for d in node.decorator_list):
            names.add(node.name)
    return names


def test_no_fixture_of_the_moved_suite_is_defined_by_another_conftest() -> None:
    others = [path for path in sorted((REPO_ROOT / "tests").rglob("conftest.py")) if path not in MOVED_SUITE_HOMES]
    defined_elsewhere = set().union(*(_fixtures(path) for path in others))

    assert {name for home in MOVED_SUITE_HOMES for name in _fixtures(home) & defined_elsewhere} == set()


def test_every_default_of_the_moved_suite_is_a_fixture_it_or_the_core_conftest_defines() -> None:
    known = _fixtures(REPO_ROOT / "tests" / "_moved_suite.py") | _fixtures(REPO_ROOT / "tests" / "conftest.py")

    assert [name for name in _moved_suite.MOVED_SUITE_DEFAULTS if name not in known] == []


def _string_targets(path: Path, call: str) -> set[str]:
    return {
        node.args[0].value
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Call)
        and ast.unparse(node.func) == call
        and node.args
        and isinstance(node.args[0], ast.Constant)
        and isinstance(node.args[0].value, str)
    }


def test_no_default_of_the_moved_suite_replaces_what_a_core_autouse_fixture_replaces() -> None:
    # A moved test's monkeypatch.undo() would restore the core fixture's stand-in, which the core fixture then leaves.
    moved = _string_targets(REPO_ROOT / "tests" / "_moved_suite.py", "monkeypatch.setattr")
    core = _string_targets(REPO_ROOT / "tests" / "conftest.py", "patch")

    assert moved & core == set()

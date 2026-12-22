# test-path: cross-cutting — pins the test helper against the root conftest's isolation fixture.
"""A cleared environment keeps every key the root fixture isolates, so the test never reads the host's teatree data."""

import ast
import os
from pathlib import Path
from unittest.mock import patch

from teatree.utils.disposable_checkout import DISPOSABLE_ROOTS_ENV
from tests._isolated_env import ISOLATION_KEYS, isolated_environ


def _keys_the_root_fixture_sets() -> set[str]:
    module = ast.parse((Path(__file__).parent / "conftest.py").read_text(encoding="utf-8"))
    fixture = next(node for node in module.body if isinstance(node, ast.FunctionDef) and node.name == "_isolate_env")
    names = {"DISPOSABLE_ROOTS_ENV": DISPOSABLE_ROOTS_ENV}
    return {
        call.args[0].value if isinstance(call.args[0], ast.Constant) else names[ast.unparse(call.args[0])]
        for call in ast.walk(fixture)
        if isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute) and call.func.attr == "setenv"
    }


def test_the_kept_keys_are_exactly_the_ones_the_root_fixture_isolates() -> None:
    assert set(ISOLATION_KEYS) == _keys_the_root_fixture_sets()


def test_the_root_fixture_sets_every_isolation_key() -> None:
    assert [key for key in ISOLATION_KEYS if not os.environ.get(key)] == []


def test_a_cleared_environment_keeps_the_test_home_and_drops_the_rest(tmp_path: Path) -> None:
    with patch.dict(os.environ, {"T3_EVAL_IN_CONTAINER": "1"}), patch.dict(os.environ, isolated_environ(), clear=True):
        assert Path.home() == tmp_path / "home"
        assert "T3_EVAL_IN_CONTAINER" not in os.environ


def test_values_are_added_to_the_kept_keys() -> None:
    assert isolated_environ({"T3_EVAL_IN_CONTAINER": "1"})["T3_EVAL_IN_CONTAINER"] == "1"

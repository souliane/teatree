"""A test that applies a logging configuration puts every logger back through ``tests/_logging_state.py`` alone."""

import ast
import logging
import logging.config
from pathlib import Path

import pytest

from teatree.config import default_logging
from tests._logging_state import logging_tree_restored
from tests.conformance._src_tree import REPO_ROOT, python_files

HOME = "tests/_logging_state.py"
_TESTS = REPO_ROOT / "tests"


def _calls(tree: ast.AST, name: str) -> bool:
    return any(
        isinstance(node, ast.Call) and name in {getattr(node.func, "attr", None), getattr(node.func, "id", None)}
        for node in ast.walk(tree)
    )


def _modules() -> dict[str, ast.Module]:
    texts = {path.relative_to(REPO_ROOT).as_posix(): path.read_text(encoding="utf-8") for path in python_files(_TESTS)}
    return {name: ast.parse(text) for name, text in texts.items() if "dictConfig" in text or ".handlers[:]" in text}


def test_every_test_that_applies_a_logging_configuration_restores_the_whole_tree() -> None:
    unrestored = {
        f"{name}::{function.name}"
        for name, tree in _modules().items()
        for function in ast.walk(tree)
        if isinstance(function, ast.FunctionDef)
        and _calls(function, "dictConfig")
        and not _calls(function, logging_tree_restored.__name__)
    }

    assert unrestored == set()


def test_no_test_module_but_the_home_puts_handlers_back_by_hand() -> None:
    by_hand = {
        name
        for name, tree in _modules().items()
        for node in ast.walk(tree)
        if isinstance(node, ast.Assign)
        and any(
            isinstance(target, ast.Subscript) and ast.unparse(target).endswith(".handlers[:]")
            for target in node.targets
        )
    }

    assert by_hand == {HOME}


def test_the_teatree_loggers_read_their_old_level_after_the_default_configuration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("teatree.paths.DATA_DIR", tmp_path)
    probe = logging.getLogger("teatree.tests.logging_probe")
    before = (probe.getEffectiveLevel(), list(logging.root.handlers))

    with logging_tree_restored():
        logging.config.dictConfig(default_logging("probe"))
        configured = probe.getEffectiveLevel()

    assert configured == logging.DEBUG
    assert (probe.getEffectiveLevel(), list(logging.root.handlers)) == before

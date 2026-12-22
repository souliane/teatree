"""The backup loop is named once, beside the mode-shape rule; registration and admission read that name."""

import ast

import pytest

from teatree.core.models.mode_shape import BACKUP_LOOP
from tests.conformance._src_tree import SRC_DIR, parsed_modules

_HOME = SRC_DIR / "core" / "models" / "mode_shape.py"
_NAME = "db_backup"
#: The scanner registry maps each scanner class to the module it lives in, which shares the loop's spelling.
_MODULE_NAMES = {"loop/scanners/_exports.py"}


def spellings(tree: ast.AST) -> list[int]:
    return sorted({node.lineno for node in ast.walk(tree) if isinstance(node, ast.Constant) and node.value == _NAME})


def test_the_home_names_the_backup_loop() -> None:
    assert BACKUP_LOOP == _NAME


def test_no_other_production_module_spells_the_backup_loop() -> None:
    offenders = {
        relative: lines
        for path, tree in parsed_modules(SRC_DIR)
        if path != _HOME
        and "migrations" not in path.parts
        and (relative := path.relative_to(SRC_DIR).as_posix()) not in _MODULE_NAMES
        and (lines := spellings(tree))
    }

    assert offenders == {}


@pytest.mark.parametrize(
    "planted",
    [
        'DB_BACKUP_LOOP_NAME = "db_backup"',
        'loop_admits("db_backup")',
        'MiniLoop(name="db_backup")',
        'loops=("db_backup",)',
    ],
)
def test_a_second_spelling_is_seen(planted: str) -> None:
    assert spellings(ast.parse(planted)) == [1]


@pytest.mark.parametrize("allowed", ["loop_admits(BACKUP_LOOP)", 'ScanSignal(kind="db_backup.due")'])
def test_a_read_of_the_home_or_a_signal_kind_is_not_a_spelling(allowed: str) -> None:
    assert spellings(ast.parse(allowed)) == []

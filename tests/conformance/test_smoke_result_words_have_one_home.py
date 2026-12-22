"""The smoke result words and the probe-to-row map live in ``smoke_rubric``; a second copy under src/ fails here.

A probe that answers a word the rubric does not know, or a row id the ticket and the follow-up spell differently,
makes the parser drop the row without a word, so both are defined once and read from there.
"""

import ast
from pathlib import Path

from teatree.smoke import smoke_rubric
from tests.conformance._src_tree import python_files

SRC = Path(__file__).resolve().parents[2] / "src"
HOME = Path(smoke_rubric.__file__).resolve()
_WORD_NAMES = frozenset({"WORKED", "FAILED", "BLOCKED"})
_ROW_SUFFIXES = frozenset({f"-{suffix}" for suffix in smoke_rubric.PROBE_ROWS.values()})
_PROBE_NAMES = frozenset(smoke_rubric.PROBE_ROWS) - set(smoke_rubric.PROBE_ROWS.values())


def _names(target: ast.expr) -> set[str]:
    if isinstance(target, ast.Name):
        return {target.id}
    if isinstance(target, ast.Tuple):
        return {name for item in target.elts for name in _names(item)}
    return set()


def _defines_the_words(tree: ast.Module) -> bool:
    return any(
        isinstance(node, ast.Assign)
        and any(_names(target) & _WORD_NAMES for target in node.targets)
        and any(
            isinstance(value, ast.Constant) and value.value in smoke_rubric.RESULTS for value in ast.walk(node.value)
        )
        for node in tree.body
    )


def _is_the_map(node: ast.expr) -> bool:
    return (isinstance(node, ast.Name) and node.id == "PROBE_ROWS") or (
        isinstance(node, ast.Attribute) and node.attr == "PROBE_ROWS"
    )


def _copies_the_map(tree: ast.Module) -> bool:
    lookups = {id(node.slice) for node in ast.walk(tree) if isinstance(node, ast.Subscript) and _is_the_map(node.value)}
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and node.value in _PROBE_NAMES and id(node) not in lookups:
            return True
        if isinstance(node, ast.JoinedStr) and node.values:
            last = node.values[-1]
            if isinstance(last, ast.Constant) and last.value in _ROW_SUFFIXES:
                return True
    return False


def _sites(check: object) -> set[str]:
    return {
        path.resolve().relative_to(SRC.resolve()).as_posix()
        for path in python_files(SRC)
        if check(ast.parse(path.read_text(encoding="utf-8")))  # type: ignore[operator]
    }


def test_only_the_rubric_defines_the_result_words() -> None:
    assert _sites(_defines_the_words) == {HOME.relative_to(SRC.resolve()).as_posix()}


def test_only_the_rubric_spells_the_probe_to_row_map() -> None:
    assert _sites(_copies_the_map) == {HOME.relative_to(SRC.resolve()).as_posix()}


def test_a_planted_copy_is_seen() -> None:
    assert _defines_the_words(ast.parse('WORKED, FAILED, BLOCKED = "worked", "failed", "blocked"'))
    assert _defines_the_words(ast.parse('BLOCKED = "blocked"'))
    assert not _defines_the_words(ast.parse('class Status:\n    BLOCKED = "blocked"'))
    assert _copies_the_map(ast.parse('ROWS = (("read", "read"), ("write", "write-back"))'))
    assert _copies_the_map(ast.parse('ROW = f"{key}-write"'))
    assert not _copies_the_map(ast.parse('COMMAND = "t3 teatree tool crm probe write-back"'))
    assert not _copies_the_map(ast.parse("ROW = f\"{key}-{smoke_rubric.PROBE_ROWS['write-back']}\""))

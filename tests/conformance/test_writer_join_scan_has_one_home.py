"""The forge writer runs one check, the live text and the merge-message scan, before any train or queue join."""

import ast
from pathlib import Path

from tests.conformance._src_tree import SRC_DIR

_WRITER = SRC_DIR / "forge_writer" / "owner_verbs.py"
_CHECK = "_join_refusal"
_JOINS = {"_merge", "_github_merge"}
_ITS_PARTS = {"_scan_refusal", "scanned_text_is_live", "scanned_merge_message"}


def _callers(tree: ast.Module) -> dict[str, set[str]]:
    callers: dict[str, set[str]] = {}
    for function in (node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)):
        for call in (node for node in ast.walk(function) if isinstance(node, ast.Call)):
            callee = call.func.attr if isinstance(call.func, ast.Attribute) else getattr(call.func, "id", "")
            callers.setdefault(callee, set()).add(function.name)
    return callers


def _check_layout(source: str) -> tuple[set[str], dict[str, set[str]]]:
    callers = _callers(ast.parse(source))
    return callers.get(_CHECK, set()), {part: callers.get(part, set()) for part in _ITS_PARTS}


def test_both_joins_call_the_one_check_and_only_it_runs_the_scan() -> None:
    joins, parts = _check_layout(Path(_WRITER).read_text(encoding="utf-8"))

    assert joins == _JOINS
    assert parts == {
        "_scan_refusal": {_CHECK},
        "scanned_text_is_live": {_CHECK},
        "scanned_merge_message": {"_scan_refusal"},
    }


def test_a_join_that_scans_by_itself_is_seen() -> None:
    planted = (
        "def _merge(self):\n    scanned_text_is_live(1, 2)\n\ndef _github_merge(self):\n    self._join_refusal()\n"
    )

    joins, parts = _check_layout(planted)

    assert (joins, parts["scanned_text_is_live"]) == ({"_github_merge"}, {"_merge"})

"""An idle coordinator costs nothing: no scanner and no timer module names the coordinating phase.

A scanner or a timer that reads coordinating tasks runs on every tick whether or not the owner wrote.
The coordinator is woken by events instead: the owner's message, and the end of a coordinating task.
"""

import ast
from collections.abc import Iterator
from pathlib import Path

from tests.conformance._src_tree import SRC_DIR, python_files

_PHASE_NAMES = frozenset({"COORDINATING_PHASE", "is_coordinating", "ANSWERING_PHASES"})
_PHASE_LITERAL = "coordinating"
_SCANNERS = SRC_DIR / "loop" / "scanners"
_LOOPS = SRC_DIR / "loops"
_EVENT_RECEIVERS = frozenset({_LOOPS / "coordinator_wake.py"})


def _scanner_and_timer_modules() -> list[Path]:
    return sorted(path for path in [*python_files(_SCANNERS), *python_files(_LOOPS)] if path not in _EVENT_RECEIVERS)


def _names_the_coordinating_phase(tree: ast.Module) -> Iterator[int]:
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and node.value == _PHASE_LITERAL:
            yield node.lineno
        elif isinstance(node, ast.Name | ast.Attribute):
            if (node.id if isinstance(node, ast.Name) else node.attr) in _PHASE_NAMES:
                yield node.lineno
        elif isinstance(node, ast.ImportFrom | ast.Import) and any(alias.name in _PHASE_NAMES for alias in node.names):
            yield node.lineno


def _offences(paths: list[Path]) -> list[str]:
    return [
        f"{path.relative_to(SRC_DIR)}:{line}"
        for path in paths
        for line in _names_the_coordinating_phase(ast.parse(path.read_text(encoding="utf-8"), filename=str(path)))
    ]


def test_no_scanner_and_no_timer_module_names_the_coordinating_phase() -> None:
    assert _offences(_scanner_and_timer_modules()) == []


def test_the_walk_covers_the_scanners_and_both_timer_modules() -> None:
    names = {path.name for path in _scanner_and_timer_modules()}

    assert {"timer_reconciler.py", "timer_chains.py", "pending_tasks.py"} <= names


def test_the_detector_sees_each_way_a_module_can_name_the_phase() -> None:
    spellings = [
        "from teatree.core.modelkit.phases import is_coordinating",
        "phase == 'coordinating'",
        "phases.COORDINATING_PHASE",
        "ANSWERING_PHASES",
    ]

    assert [list(_names_the_coordinating_phase(ast.parse(source))) for source in spellings] == [[1]] * len(spellings)

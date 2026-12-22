"""The repeated-park threshold has one home: ``core/factory/stuck_ticket_halt.py``."""

import ast
from pathlib import Path

from tests.conformance._src_tree import python_files

SRC = Path(__file__).resolve().parents[2] / "src"
HOME = "teatree/core/factory/stuck_ticket_halt.py"


def _definers(root: Path) -> set[str]:
    found = set()
    for path in python_files(root):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            targets = [*getattr(node, "targets", ()), *filter(None, [getattr(node, "target", None)])]
            if any(isinstance(target, ast.Name) and "REPEATED_PARK" in target.id for target in targets):
                found.add(str(path.relative_to(root)))
    return found


def test_only_the_halt_module_defines_the_threshold() -> None:
    assert _definers(SRC) == {HOME}


def test_the_scan_sees_a_second_definition(tmp_path: Path) -> None:
    (tmp_path / "second.py").write_text("_REPEATED_PARK_THRESHOLD = 3\n", encoding="utf-8")

    assert _definers(tmp_path) == {"second.py"}

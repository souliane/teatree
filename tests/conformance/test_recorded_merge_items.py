"""The scanner and merge gate share one decision about the items a recorded verdict still owes."""

import ast
from pathlib import Path

from tests.conformance._src_tree import python_files

_ROOT = Path(__file__).resolve().parents[2] / "src" / "teatree"


def test_unmet_merge_items_have_a_single_definition_outside_gate_execution() -> None:
    owners = {
        file.relative_to(_ROOT).as_posix()
        for file in python_files(_ROOT)
        if "def unmet_items(" in (source := file.read_text())
        and any(
            isinstance(node, ast.FunctionDef) and node.name == "unmet_items" for node in ast.walk(ast.parse(source))
        )
    }
    assert owners == {"core/gates/merge_item_waiver.py"}

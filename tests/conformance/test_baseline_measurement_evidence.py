"""Matrix cells own the definition of a measured trial for tier selection."""

import ast
from pathlib import Path


def test_baseline_derivation_uses_the_matrix_cell_measurement_predicate() -> None:
    path = Path(__file__).resolve().parents[2] / "src/teatree/cli/eval/set_baseline.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    attributes = {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
    assert "measured" in attributes
    assert attributes.isdisjoint({"skipped", "errored", "trials"})

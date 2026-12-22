"""One lookup covers the data read from disk on a scoped test run."""

import ast
from pathlib import Path


def test_source_and_data_paths_reach_the_same_reader_lookup() -> None:
    path = Path(__file__).resolve().parents[2] / "src/teatree/quality/affected_tests.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    calls = [
        call
        for call in ast.walk(tree)
        if isinstance(call, ast.Call) and isinstance(call.func, ast.Name) and call.func.id == "reader_lookup"
    ]
    assert len(calls) == 1
    inputs = {node.attr for node in ast.walk(calls[0]) if isinstance(node, ast.Attribute)}
    assert {"scoped_reference_mapped", "scoped_src", "scoped_tests"} <= inputs

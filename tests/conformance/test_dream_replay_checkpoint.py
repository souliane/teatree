"""Consolidation commits source checkpoints through the ledger outcome."""

import ast

from tests.conformance._src_tree import SRC_DIR, parsed_file


def test_only_the_ledger_accepted_batches_commit_read_marks() -> None:
    dream = SRC_DIR / "loops/dream"
    writers = [
        path.name
        for path in dream.glob("*.py")
        for call in ast.walk(parsed_file(path))
        if isinstance(call, ast.Call) and getattr(call.func, "id", "") == "commit_read_marks"
    ]
    assert writers == ["engine.py"]
    assert "accepted_marks" in {
        node.attr for node in ast.walk(parsed_file(dream / "engine.py")) if isinstance(node, ast.Attribute)
    }

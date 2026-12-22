"""Ship adopts and records requests using the same open-state evidence."""

import ast
from pathlib import Path

import teatree


def test_ship_checks_the_same_open_state_when_adopting_and_after_creating() -> None:
    root = Path(teatree.__file__).parent / "core"
    for filename, check in (
        ("runners/ship_pr_adoption.py", "is_open"),
        ("runners/ship.py", "open_refusal"),
        ("management/commands/_ensure_pr.py", "open_refusal"),
    ):
        tree = ast.parse((root / filename).read_text(encoding="utf-8"))
        attributes = {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
        assert check in attributes, filename
        assert "get_pr_open_state" not in attributes, filename

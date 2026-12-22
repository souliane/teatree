"""Doctor annotations preserve the live Ticket model's methods."""

import ast
from pathlib import Path

from teatree.core.models import Ticket


def test_retro_health_annotations_do_not_replace_ticket_methods() -> None:
    root = Path(__file__).resolve().parents[2] / "src/teatree/cli/doctor"
    module = ast.parse((root / "checks_stale_retro_recorded.py").read_text(encoding="utf-8"))
    collisions = {
        keyword.arg
        for node in ast.walk(module)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "annotate"
        for keyword in node.keywords
        if keyword.arg and callable(getattr(Ticket, keyword.arg, None))
    }
    assert not collisions

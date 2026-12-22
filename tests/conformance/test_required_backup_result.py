"""Both ways to request a control database backup apply the same success condition."""

import ast
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[2] / "src" / "teatree"


@pytest.mark.parametrize("caller", ["core/management/commands/db_backup.py", "loop/mechanical_db_backup.py"])
def test_backup_callers_use_the_required_snapshot(caller: str) -> None:
    tree = ast.parse((SRC / caller).read_text(encoding="utf-8"))
    calls = [node.func.id for node in ast.walk(tree) if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)]
    assert calls.count("required_snapshot") == 1
    assert not any(isinstance(node, ast.Attribute) and node.attr == "created" for node in ast.walk(tree))

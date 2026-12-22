"""The ruff switch that keeps a run from writing has one definition, and every reader imports it."""

import ast
from pathlib import Path

from teatree.agent_sandbox.ruff_read_only import RUFF_READ_ONLY

SRC = Path(__file__).resolve().parents[2] / "src"
HOME = SRC / "teatree" / "agent_sandbox" / "ruff_read_only.py"


def test_the_switch_is_spelled_once_under_src() -> None:
    spelled = sorted(
        str(path.relative_to(SRC))
        for path in SRC.rglob("*.py")
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Constant) and node.value == RUFF_READ_ONLY
    )

    assert spelled == [str(HOME.relative_to(SRC))]

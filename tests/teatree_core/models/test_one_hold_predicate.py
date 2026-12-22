"""Whether a self-review holds is decided in one module; every other reader asks a named question."""

import ast
from pathlib import Path

SRC = Path(__file__).resolve().parents[3] / "src" / "teatree"
HOME = SRC / "core" / "models" / "self_review.py"


def _readers_of(attribute: str) -> list[str]:
    return sorted(
        f"{path.relative_to(SRC)}:{node.lineno}"
        for path in SRC.rglob("*.py")
        if path != HOME
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Attribute) and node.attr == attribute
    )


def test_no_module_but_the_home_reads_is_hold() -> None:
    assert _readers_of("is_hold") == []


def test_the_home_defines_the_predicate_the_others_read() -> None:
    defined = {
        node.name for node in ast.walk(ast.parse(HOME.read_text(encoding="utf-8"))) if isinstance(node, ast.FunctionDef)
    }

    assert {"is_hold", "requires_new_head", "passed", "open_hold_for"} <= defined

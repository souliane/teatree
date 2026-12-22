"""Only `summary_bullet` writes a review note's `` - `file`: `` bullet, in every code that posts a review."""

import ast

from tests.conformance._src_tree import SRC_DIR, parsed_modules

_HOME = SRC_DIR / "core" / "review" / "summary_bullet.py"
_REVIEW_POSTERS = (SRC_DIR / "backends", SRC_DIR / "core" / "review", SRC_DIR / "cli" / "review", SRC_DIR / "agents")


def _opens_a_file_bullet(node: ast.JoinedStr) -> bool:
    first = node.values[0] if node.values else None
    return isinstance(first, ast.Constant) and isinstance(first.value, str) and first.value.startswith("- `")


def test_no_second_place_writes_a_summary_bullet() -> None:
    writers = [
        f"{path.relative_to(SRC_DIR)}:{node.lineno}"
        for path, module in parsed_modules(SRC_DIR)
        if path != _HOME and any(path.is_relative_to(home) for home in _REVIEW_POSTERS)
        for node in ast.walk(module)
        if isinstance(node, ast.JoinedStr) and _opens_a_file_bullet(node)
    ]
    assert writers == []

"""The ``carried_by`` ticket key has one home: ``core/models/carrier_freeze.py`` writes and reads it."""

import ast
from pathlib import Path

from tests.conformance._src_tree import SRC_DIR, parsed_modules

KEY = "carried_by"
HOME = "core/models/carrier_freeze.py"


def _spellers(root: Path) -> set[str]:
    return {
        str(path.relative_to(root))
        for path, tree in parsed_modules(root)
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and node.value == KEY
    }


def test_only_the_carrier_home_spells_the_key() -> None:
    assert _spellers(SRC_DIR) == {HOME}


def test_the_scan_sees_a_second_spelling(tmp_path: Path) -> None:
    (tmp_path / "second.py").write_text("url = ticket.extra.get('carried_by')\n", encoding="utf-8")

    assert _spellers(tmp_path) == {"second.py"}

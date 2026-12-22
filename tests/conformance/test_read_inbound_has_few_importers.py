"""The model reader leaves the routing path: only these modules name ``read_inbound``; the cycle asks for a default."""

import ast
from pathlib import Path

from tests.conformance._src_tree import SRC_DIR, src_modules

ALLOWED = frozenset({"loop/inbound_reading.py", "loop/reply_replay.py", "loop/scanners/askuserquestion_reply.py"})


def _names_read_inbound(tree: ast.AST) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id == "read_inbound":
            return True
        if isinstance(node, ast.Attribute) and node.attr == "read_inbound":
            return True
        if isinstance(node, ast.alias) and node.name == "read_inbound":
            return True
    return False


def test_only_the_allowed_modules_name_the_model_reader() -> None:
    found = {
        str(path.relative_to(SRC_DIR))
        for path, tree in src_modules()
        if _names_read_inbound(tree) and str(path.relative_to(SRC_DIR)) not in ALLOWED
    }

    assert found == set()


def test_every_allowed_module_exists() -> None:
    assert [module for module in ALLOWED if not (SRC_DIR / module).is_file()] == []


def test_the_scan_sees_an_import_and_an_attribute_spelling(tmp_path: Path) -> None:
    imported = tmp_path / "imported.py"
    imported.write_text("from teatree.loop.inbound_reading import read_inbound\n", encoding="utf-8")
    attribute = tmp_path / "attribute.py"
    attribute.write_text("import m\nx = m.read_inbound\n", encoding="utf-8")

    assert _names_read_inbound(ast.parse(imported.read_text(encoding="utf-8")))
    assert _names_read_inbound(ast.parse(attribute.read_text(encoding="utf-8")))

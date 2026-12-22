"""The loop and overlay preflights share the transport's scope reader."""

import ast

from tests.conformance._src_tree import REPO_ROOT, parsed_file


def test_preflights_use_the_shared_reader_without_decoding_scope_fields_again() -> None:
    for module in ("core", "box_probe"):
        tree = parsed_file(REPO_ROOT / f"src/teatree/{module}/connector_preflight.py")
        assert any(
            isinstance(node, ast.ImportFrom)
            and node.module == "teatree.core.connector_keys"
            and any(name.name == "granted_scopes" for name in node.names)
            for node in tree.body
        ), module
        assert not any(
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "get"
            and any(ast.unparse(arg) in {"'scopes'", "'_granted_scopes'", "GRANTED_SCOPES_KEY"} for arg in node.args)
            for node in ast.walk(tree)
        ), module

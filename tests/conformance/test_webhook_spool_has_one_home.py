"""Every producer and drainer reaches the spool through its single filesystem owner."""

import ast

from tests.conformance._src_tree import every_src_module, spells


def test_the_spool_directory_has_one_runtime_reader() -> None:
    readers = {
        path
        for path, tree in every_src_module()
        if path != "teatree/settings.py"
        and (
            spells(tree, "WEBHOOK_SPOOL_DIR")
            or any(isinstance(node, ast.Attribute) and node.attr == "WEBHOOK_SPOOL_DIR" for node in ast.walk(tree))
        )
    }

    assert readers == {"teatree/core/views/_webhook_spool.py"}

"""Periodic and pre-migration control database dumps share one publisher."""

import ast

from tests.conformance._src_tree import every_src_module

_PUBLISHER = "teatree/utils/django_db/backup.py"
_TARGET_IMPORTER = "teatree/utils/django_db/importer.py"


def test_control_database_dumps_are_written_in_one_place() -> None:
    writers = [
        path
        for path, tree in every_src_module()
        if path != _TARGET_IMPORTER
        for node in ast.walk(tree)
        if isinstance(node, ast.List | ast.Tuple)
        and node.elts
        and isinstance(node.elts[0], ast.Constant)
        and node.elts[0].value == "pg_dump"
    ]
    assert writers == [_PUBLISHER]

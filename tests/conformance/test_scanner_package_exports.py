"""The package advertises each scanner from its defining module without loading its siblings."""

import ast
from importlib import import_module
from pathlib import Path

from teatree.loop import scanners


def test_each_public_scanner_has_one_deferred_export_and_keeps_its_identity() -> None:
    path = Path(scanners.__file__)
    tree = ast.parse(path.read_text(encoding="utf-8"))
    eager = [
        node.module
        for node in tree.body
        if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("teatree.loop.scanners.")
    ]
    assert not eager
    declared = {
        name.asname or name.name: (node.module, name.name)
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("teatree.loop.scanners.")
        for name in node.names
    }
    assert set(scanners.__all__) == set(declared)
    for name, (module, attribute) in declared.items():
        assert getattr(scanners, name) is getattr(import_module(module), attribute)

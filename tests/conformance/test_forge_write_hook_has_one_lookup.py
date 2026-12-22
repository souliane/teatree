"""The registered forge-write guard is looked up in one place, so no forge client can write around it."""

import ast
from pathlib import Path

from tests.conformance._src_tree import SRC_DIR, parsed_file, python_files

HOME = "core/overlays/forge_write_hook.py"


def _reads_the_hook(tree: ast.Module) -> bool:
    return any(isinstance(node, ast.Attribute) and node.attr == "forge_writes" for node in ast.walk(tree))


def test_only_the_home_reads_the_registered_guard() -> None:
    readers = {
        str(path.relative_to(SRC_DIR)) for path in python_files(Path(SRC_DIR)) if _reads_the_hook(parsed_file(path))
    }

    assert readers == {HOME}


def test_the_rule_sees_a_second_lookup() -> None:
    planted = ast.parse("hook = next(filter(None, (overlay.forge_writes for overlay in overlays)), None)\n")

    assert _reads_the_hook(planted)

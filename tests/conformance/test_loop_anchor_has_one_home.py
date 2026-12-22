"""The loop's internal anchor is spelled once, names no forge, and no live module keeps the old one."""

import ast

from teatree.utils.url_slug import SYNTHETIC_LOOP_UMBRELLA_URL
from tests.conformance._src_tree import SRC_DIR, src_modules

HOME = "utils/url_slug.py"
#: The anchor the loop used before its own; no live module may keep it.
OLD_ANCHOR = "https://github.com/souliane/teatree/issues/3009"


def _spells(tree: ast.Module, text: str) -> bool:
    return any(
        isinstance(node, ast.Constant) and isinstance(node.value, str) and text in node.value for node in ast.walk(tree)
    )


def test_only_the_home_spells_the_anchor() -> None:
    spellers = sorted(
        str(path.relative_to(SRC_DIR))
        for path, tree in src_modules()
        if "migrations" not in path.parts and _spells(tree, SYNTHETIC_LOOP_UMBRELLA_URL)
    )
    assert spellers == [HOME], f"a second module spells the loop anchor: {spellers}"


def test_no_live_module_keeps_the_old_anchor() -> None:
    keepers = sorted(
        str(path.relative_to(SRC_DIR))
        for path, tree in src_modules()
        if "migrations" not in path.parts and _spells(tree, OLD_ANCHOR)
    )
    assert not keepers, f"the old anchor is still used: {keepers}"


def test_the_anchor_never_resolves() -> None:
    assert ".invalid/" in SYNTHETIC_LOOP_UMBRELLA_URL

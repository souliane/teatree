"""The default overlay's settings module is loaded in two places only: the overlay class and the one bound builder."""

import ast
from pathlib import Path

from tests.conformance._src_tree import python_files

_ROOT = Path(__file__).resolve().parents[2]
_SETTINGS = "teatree.seam_default.overlay_settings"
_BUILDERS = {"src/teatree/seam_default/credentials.py", "src/teatree/seam_default/config.py"}
_TREES = ("src", "tests", "scripts", "hooks")


def _loads_the_factory_settings(source: str) -> bool:
    return _SETTINGS in source and any(
        isinstance(node, ast.keyword)
        and node.arg == "settings_module"
        and isinstance(node.value, ast.Constant)
        and node.value.value == _SETTINGS
        for node in ast.walk(ast.parse(source))
    )


def test_only_the_overlay_class_and_the_bound_builder_load_the_factory_settings_module() -> None:
    found = {
        path.relative_to(_ROOT).as_posix()
        for tree in _TREES
        for path in python_files(_ROOT / tree)
        if _loads_the_factory_settings(path.read_text(encoding="utf-8"))
    }

    assert found == _BUILDERS


def test_the_scan_sees_a_second_builder_and_ignores_another_settings_module() -> None:
    assert _loads_the_factory_settings(
        f'config = OverlayConfig(settings_module="{_SETTINGS}", overlay_name="t3-teatree")'
    )
    assert not _loads_the_factory_settings('config = OverlayConfig(settings_module="another.settings")')

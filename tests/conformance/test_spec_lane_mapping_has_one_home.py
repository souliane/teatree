"""No module maps a changed e2e spec directory to its lane by hand; the mapping left with the product facets."""

import ast
from pathlib import Path

from tests.conformance._src_tree import SRC_DIR, python_files

LANE_DIRECTORIES = "playwright/web/tests"


def _names_lane_directories(tree: ast.AST) -> bool:
    return any(
        isinstance(node, ast.Constant) and isinstance(node.value, str) and LANE_DIRECTORIES in node.value
        for node in ast.walk(tree)
    )


def lane_table_homes(root: Path) -> set[str]:
    return {
        str(path.relative_to(root))
        for path in python_files(root)
        if _names_lane_directories(ast.parse(path.read_text(encoding="utf-8")))
    }


def test_no_module_maps_a_spec_directory_to_its_lane() -> None:
    assert lane_table_homes(SRC_DIR) == set()


def test_a_second_definition_of_the_mapping_is_found(tmp_path: Path) -> None:
    (tmp_path / "home.py").write_text('LANES = ("e2e/playwright/web/tests/smoke/",)\n', encoding="utf-8")
    (tmp_path / "copy.py").write_text('SMOKE = f"e2e/playwright/web/tests/{suite}/"\n', encoding="utf-8")
    (tmp_path / "unrelated.py").write_text('LANES = ("e2e/specs/specs/",)\n', encoding="utf-8")

    assert lane_table_homes(tmp_path) == {"home.py", "copy.py"}

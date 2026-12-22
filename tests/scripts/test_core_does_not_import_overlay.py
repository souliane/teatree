"""Core never imports an instance package; only the project wiring names both."""

import ast
from pathlib import Path

import pytest

from teatree.instance_packages import INSTANCE_DIRS, INSTANCE_MODULES, PROJECT_WIRING
from tests._factory_owned import REPO_ROOT

CORE_SOURCE = Path(__file__).resolve().parents[2] / "src" / "teatree"
OVERLAY_PACKAGES = frozenset(INSTANCE_MODULES)
INSTANCE_ROOTS = tuple(REPO_ROOT / directory for directory in INSTANCE_DIRS)
WIRING = frozenset(CORE_SOURCE / f"{module.removeprefix('teatree.').replace('.', '/')}.py" for module in PROJECT_WIRING)


def _names_the_overlay(dotted: str) -> bool:
    return any(dotted == package or dotted.startswith(f"{package}.") for package in OVERLAY_PACKAGES)


def overlay_imports(source: str) -> list[str]:
    found: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            found += [alias.name for alias in node.names if _names_the_overlay(alias.name)]
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and _names_the_overlay(node.module or ""):
            found.append(node.module or "")
    return found


@pytest.mark.parametrize(
    "source",
    [
        pytest.param("import teatree.ops.thing", id="import"),
        pytest.param("from teatree.seam_default import overlay", id="from-import"),
        pytest.param("def run():\n    from teatree.ops.thing import value\n", id="function-local"),
    ],
)
def test_an_import_of_the_overlay_is_found(source: str) -> None:
    assert overlay_imports(source)


def test_a_package_that_merely_starts_with_the_same_letters_is_not_the_overlay() -> None:
    assert overlay_imports("import operator\nfrom operations import run\nfrom .factory import value\n") == []


def test_no_core_module_imports_the_overlay() -> None:
    found = {
        str(path.relative_to(CORE_SOURCE)): imports
        for path in CORE_SOURCE.rglob("*.py")
        if path not in WIRING and not any(root in path.parents for root in INSTANCE_ROOTS)
        if (imports := overlay_imports(path.read_text(encoding="utf-8")))
    }

    assert found == {}

"""Fitness function: no instance leaf module imports the seam default's top.

Covers every module of the instance packages except the top itself (``SEAM_DEFAULT_HUB``) and the
Django ``management`` / ``migrations`` trees, resolving both absolute and relative imports. The
import-linter ``forbidden`` contract is the belt; this is the braces that cannot go stale as modules
are added.
"""

import ast
from collections.abc import Iterable
from pathlib import Path

import pytest

from teatree.instance_packages import SEAM_DEFAULT_HUB
from tests._factory_owned import SRC_ROOT, instance_sources

_SRC = SRC_ROOT.parent
_REACHES_THE_TOP = ("teatree.ops.management", "teatree.ops.migrations")


def _within(dotted: str, roots: tuple[str, ...]) -> bool:
    return any(dotted == root or dotted.startswith(f"{root}.") for root in roots)


def _dotted(module_path: Path, root: Path) -> str:
    return ".".join(module_path.relative_to(root).with_suffix("").parts)


def _leaf_modules(paths: Iterable[Path], root: Path) -> list[Path]:
    return sorted(
        path
        for path in paths
        if path.name != "__init__.py" and not _within(_dotted(path, root), (*SEAM_DEFAULT_HUB, *_REACHES_THE_TOP))
    )


def _dotted_package(module_path: Path, root: Path) -> str:
    return ".".join(module_path.relative_to(root).parts[:-1])


def _resolved_from_module(node: ast.ImportFrom, package: str) -> str:
    if not node.level:
        return node.module or ""
    parts = package.split(".")
    base = parts[: max(len(parts) - node.level + 1, 0)]
    return ".".join([*base, node.module] if node.module else base)


def _is_overlay_top(dotted: str) -> bool:
    return _within(dotted, SEAM_DEFAULT_HUB)


def _imports_overlay_top(module_path: Path, root: Path) -> bool:
    package = _dotted_package(module_path, root)
    tree = ast.parse(module_path.read_text(encoding="utf-8"), filename=str(module_path))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            resolved = _resolved_from_module(node, package)
            if _is_overlay_top(resolved) or any(_is_overlay_top(f"{resolved}.{a.name}") for a in node.names):
                return True
        elif isinstance(node, ast.Import) and any(_is_overlay_top(alias.name) for alias in node.names):
            return True
    return False


def _assert_no_back_edge(module_path: Path, root: Path) -> None:
    assert not _imports_overlay_top(module_path, root), (
        f"{module_path.relative_to(root)} imports the seam default's top — a leaf -> top back-edge. "
        "Read the secret/config primitive directly instead of constructing the overlay."
    )


@pytest.mark.parametrize("module_path", _leaf_modules(instance_sources(), _SRC), ids=lambda p: str(p.relative_to(_SRC)))
def test_leaf_module_does_not_import_overlay_top(module_path: Path) -> None:
    _assert_no_back_edge(module_path, _SRC)


@pytest.mark.parametrize(
    "back_edge",
    [
        "import teatree.seam_default.overlay",
        "from teatree.seam_default import overlay",
        "from ..overlay import overlay",
        "from .. import overlay",
    ],
)
def test_gate_reddens_on_a_back_edge_planted_in_a_nested_module(tmp_path: Path, back_edge: str) -> None:
    package = tmp_path / "teatree" / "seam_default"
    (package / "e2e").mkdir(parents=True)
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "e2e" / "__init__.py").write_text("", encoding="utf-8")
    planted = package / "e2e" / "vacuity.py"
    planted.write_text(f"{back_edge}\n", encoding="utf-8")

    assert _leaf_modules(tmp_path.rglob("*.py"), tmp_path) == [planted]
    with pytest.raises(AssertionError, match="leaf -> top back-edge"):
        _assert_no_back_edge(planted, tmp_path)

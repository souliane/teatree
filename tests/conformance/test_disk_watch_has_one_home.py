"""Free inodes are read and judged in one place each, and one reaper sweeps the workspace root."""

import ast
from pathlib import Path

from tests.conformance._src_tree import SRC_DIR, parsed_modules

INODE_READER = "utils/disk_probe.py"
ADMISSION_METRICS = "core/admission/measured_host.py"
FLOOR_HOME = "core/cleanup/reclaim_pressure.py"
SCRATCH_HOME = "core/retention/scratch.py"
WORKSPACE_SWEEP = "core/retention/workspace_scratch.py"
_INODE_FIELDS = {"f_favail", "f_ffree", "f_files"}


def _modules(root: Path) -> list[tuple[str, ast.Module]]:
    return [(str(path.relative_to(root)), tree) for path, tree in parsed_modules(root)]


def inode_readers(root: Path) -> set[str]:
    return {
        path
        for path, tree in _modules(root)
        if any(isinstance(node, ast.Attribute) and node.attr in _INODE_FIELDS for node in ast.walk(tree))
    }


_ORDERING = (ast.Lt, ast.LtE, ast.Gt, ast.GtE)


def _spells_inodes(node: ast.AST) -> bool:
    spelled = getattr(node, "attr", None) or getattr(node, "id", None) or getattr(node, "name", None) or ""
    return "inode" in spelled


def _orders(node: ast.AST) -> bool:
    return isinstance(node, ast.Compare) and any(isinstance(op, _ORDERING) for op in node.ops)


def _judges_inodes(tree: ast.Module) -> bool:
    for node in ast.walk(tree):
        if _orders(node) and any(_spells_inodes(side) for side in (node.left, *node.comparators)):
            return True
        if isinstance(node, ast.FunctionDef) and _spells_inodes(node) and any(map(_orders, ast.walk(node))):
            return True
    return False


def inode_floor_judges(root: Path) -> set[str]:
    return {path for path, tree in _modules(root) if _judges_inodes(tree)}


def scratch_sweep_builders(root: Path) -> set[str]:
    return {
        path
        for path, tree in _modules(root)
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "ScratchSweep"
    }


def test_free_inodes_are_read_only_by_the_disk_probe_and_the_admission_metrics() -> None:
    assert inode_readers(SRC_DIR) == {INODE_READER, ADMISSION_METRICS}


def test_the_inode_floor_is_judged_only_in_the_reclaim_policy() -> None:
    assert inode_floor_judges(SRC_DIR) == {FLOOR_HOME}


def test_only_the_scratch_home_builds_a_scratch_reaper() -> None:
    assert scratch_sweep_builders(SRC_DIR) == {SCRATCH_HOME, WORKSPACE_SWEEP}


def test_each_scan_sees_a_second_definition(tmp_path: Path) -> None:
    (tmp_path / "second.py").write_text(
        "import os\nfree = os.statvfs('/').f_favail\nshort = free_inodes < 10\nsweep = ScratchSweep(root=root)\n",
        encoding="utf-8",
    )

    assert inode_readers(tmp_path) == {"second.py"}
    assert inode_floor_judges(tmp_path) == {"second.py"}
    assert scratch_sweep_builders(tmp_path) == {"second.py"}

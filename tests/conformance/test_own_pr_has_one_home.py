"""Which open PRs are the instance's own has one home: ``core/review/pr_inventory.own_work`` reads ``owned``."""

import ast
from pathlib import Path

from tests.conformance._src_tree import SRC_DIR, parsed_modules

HOME = "core/review/pr_inventory.py"


def _reads_owned(tree: ast.Module) -> bool:
    called = {id(node.func) for node in ast.walk(tree) if isinstance(node, ast.Call)}
    return any(
        isinstance(node, ast.Attribute)
        and node.attr == "owned"
        and isinstance(node.ctx, ast.Load)
        and id(node) not in called
        for node in ast.walk(tree)
    )


def _readers(root: Path) -> set[str]:
    return {str(path.relative_to(root)) for path, tree in parsed_modules(root) if _reads_owned(tree)}


def test_only_the_inventory_decides_whether_a_pr_is_owned() -> None:
    assert _readers(SRC_DIR) == {HOME}


def test_the_scan_sees_a_second_reader_and_not_a_call(tmp_path: Path) -> None:
    (tmp_path / "second.py").write_text("foreign = entry.owned is False\n", encoding="utf-8")
    (tmp_path / "writer.py").write_text("MrTextWriter.owned(url).publish()\n", encoding="utf-8")

    assert _readers(tmp_path) == {"second.py"}

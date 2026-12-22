"""Merge gates use the explicit factory-bot authorship grant."""

import ast
from pathlib import Path

from tests._factory_owned import SRC_ROOT
from tests.conformance._src_tree import python_files

SRC = SRC_ROOT
MERGE_GATES = frozenset({"approvals/admin_merge_approval.py", "forge_writer/owner_gate.py"})


def _canonical_membership(root: Path) -> set[str]:
    """Modules testing a canonical project path for membership of the factory's own repos."""
    return {
        str(path.relative_to(root))
        for path in python_files(root)
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Compare)
        and "canonical_project_path" in ast.unparse(node.left)
        and any(name in ast.unparse(node.comparators) for name in ("factory_own_project_paths", "bot_authored_slugs"))
    }


def _calling(root: Path) -> set[str]:
    return {
        str(path.relative_to(root))
        for path in python_files(root)
        if any(
            isinstance(node, ast.Call)
            and getattr(node.func, "id", "") == "allows"
            and any(isinstance(arg, ast.Attribute) and arg.attr == "WRITE_AS_BOT" for arg in node.args)
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        )
    }


def test_only_the_predicate_tests_a_canonical_path_against_the_factory_repos() -> None:
    assert _canonical_membership(SRC) == set()


def test_both_merge_gates_ask_the_one_predicate() -> None:
    assert _calling(SRC) >= MERGE_GATES


def test_the_scan_sees_a_second_copy(tmp_path: Path) -> None:
    (tmp_path / "copy.py").write_text("ours = canonical_project_path(slug) in factory_own_project_paths\n")
    (tmp_path / "reader.py").write_text("ours = canonical_project_path(slug) in bot_authored_slugs()\n")

    assert _canonical_membership(tmp_path) == {"copy.py", "reader.py"}

"""Whether a ticket's checkout holds work to ship is answered in ``core/models/shippable_work.py`` only.

A second reader of commits ahead or of uncommitted tracked changes is a second answer that can disagree with it.
"""

import ast
from pathlib import Path

from tests.conformance._src_tree import SRC_DIR, python_files

HOME = "core/models/shippable_work.py"
PROBES = "core/models/ticket_worktree_checks.py"
LANDING = "agents/landing_verification.py"


def _callers(root: Path, name: str) -> set[str]:
    found = set()
    for path in python_files(root):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call):
                called = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
                if called == name:
                    found.add(path.relative_to(root).as_posix())
    return found


def test_only_the_home_turns_commits_ahead_into_a_shipping_decision() -> None:
    assert _callers(SRC_DIR, "worktree_has_commits_ahead") == {HOME, LANDING}


def test_only_the_home_and_the_dirty_guard_read_uncommitted_tracked_changes() -> None:
    assert _callers(SRC_DIR, "has_tracked_changes") == {HOME, PROBES}


def test_the_scan_sees_a_second_reader(tmp_path: Path) -> None:
    (tmp_path / "second.py").write_text("ahead = worktree_has_commits_ahead(row)\n", encoding="utf-8")

    assert _callers(tmp_path, "worktree_has_commits_ahead") == {"second.py"}

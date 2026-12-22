"""The status report and waiting alert delegate ticket link selection to the same reader."""

import ast

from tests.conformance._src_tree import REPO_ROOT, parsed_file


def test_reporting_surfaces_do_not_rebuild_the_stored_ticket_link_selection() -> None:
    src = REPO_ROOT / "src/teatree"
    for surface in ("incidents/idle_with_pending.py", "core/checking_report/status.py"):
        tree = parsed_file(src / surface)
        assert not any(isinstance(node, ast.Constant) and node.value == "pr_urls" for node in ast.walk(tree)), surface
        assert any(
            isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "ticket_urls"
            for node in ast.walk(tree)
        ), surface

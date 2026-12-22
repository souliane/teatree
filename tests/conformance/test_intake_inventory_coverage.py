"""Only the intake walk reconciles the waiting inventory against a discovery pass."""

import ast

from tests.conformance._src_tree import SRC_DIR, python_files


def test_only_the_intake_walk_syncs_waiting_candidates() -> None:
    scanners = SRC_DIR / "loop" / "scanners"
    readers = {
        path.relative_to(scanners).as_posix()
        for path in python_files(scanners)
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Call) and ast.unparse(node.func) == "UnclaimedIntakeCandidate.objects.sync"
    }
    assert readers == {"issue_intake_walk.py"}

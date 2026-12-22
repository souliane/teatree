"""Drain reporting and repair obtain the effective stored gate through one reader."""

import ast

from tests.conformance._src_tree import SRC_DIR, parsed_file


def test_the_doctor_and_statusline_share_the_observed_drain_reader() -> None:
    sources = [
        SRC_DIR / "loop/drain.py",
        SRC_DIR / "loop/statusline_loops.py",
        SRC_DIR / "cli/worker_status.py",
        SRC_DIR / "cli/doctor/self_heal_quiescing.py",
    ]
    readers = [
        (path.name, node.name)
        for path in sources
        for node in parsed_file(path).body
        if isinstance(node, ast.FunctionDef)
        and any(isinstance(use, ast.Attribute) and use.attr == "get_effective_with_scope" for use in ast.walk(node))
    ]
    assert readers == [("drain.py", "_stored_drain")]

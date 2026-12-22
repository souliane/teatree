"""Both worker status formats present the park decision made by the task model."""

import ast

from tests.conformance._src_tree import SRC_DIR, parsed_file


def test_pending_waits_use_the_task_park_and_attempt_marker_contracts() -> None:
    report = parsed_file(SRC_DIR / "core/factory/pending_waits.py")
    assert any(isinstance(node, ast.Name) and node.id == "_claimable_now_q" for node in ast.walk(report))
    assert any(isinstance(node, ast.Name) and node.id == "PARK_ERROR_PREFIXES" for node in ast.walk(report))
    cli = parsed_file(SRC_DIR / "cli/worker_status.py")
    assert not any(
        isinstance(node, ast.Attribute) and node.attr in {"not_before", "attempts"} for node in ast.walk(cli)
    )

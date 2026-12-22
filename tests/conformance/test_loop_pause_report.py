"""The box and the watcher use the same reading of manual loop pauses."""

import ast
from pathlib import Path

import teatree
from tests.conformance._src_tree import calls

ROOT = Path(teatree.__file__).parent


def test_the_probe_reads_all_orders_and_the_watcher_selects_from_that_same_reading() -> None:
    probe = ast.parse((ROOT / "box_probe/box_probe_loops.py").read_text(encoding="utf-8"))
    drift = ast.parse((ROOT / "box_probe/loop_drift.py").read_text(encoding="utf-8"))
    watcher = ast.parse((ROOT / "owner_asks/coordinator_watch.py").read_text(encoding="utf-8"))

    assert calls(probe, "ordered_off_loops")
    assert calls(watcher, "ordered_off_past_due")
    assert calls(drift, "ordered_off_loops")
    assert not any(
        isinstance(node, ast.Attribute) and node.attr == "override_expected_lift_at"
        for consumer in (probe, watcher)
        for node in ast.walk(consumer)
    )

from unittest.mock import patch

import pytest

from teatree.box_probe import box_pressure_evidence
from teatree.core.overlay_loader import get_overlay
from teatree.loop.self_improve.detectors.base import ActionRung, DetectorReport
from teatree.loop.self_improve.memory_snapshot import box_memory_snapshot

CORE_SNAPSHOT_HEADING = "Box memory snapshot ("


def _memory_report() -> DetectorReport:
    return DetectorReport(
        detector="pressure_incident",
        dedup_key="pressure_incident::memory",
        state_hash="probe",
        severity="warn",
        max_rung=ActionRung.TICKET,
        requested_rung=ActionRung.TICKET,
        summary="pressure probe",
        payload={"cause": "memory"},
    )


def test_the_overlay_evidence_replaces_the_core_snapshot() -> None:
    with patch.object(box_pressure_evidence, "ticket_evidence", return_value="evidence from the overlay") as evidence:
        snapshot = box_memory_snapshot(_memory_report())

    assert snapshot == "evidence from the overlay"
    evidence.assert_called_once()


def test_with_no_hook_on_the_overlay_the_core_snapshot_is_taken(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_overlay("t3-teatree"), "memory_evidence", None)

    with patch.object(box_pressure_evidence, "ticket_evidence", return_value="never asked") as evidence:
        snapshot = box_memory_snapshot(_memory_report())

    assert snapshot.startswith(CORE_SNAPSHOT_HEADING)
    evidence.assert_not_called()


def test_an_empty_answer_leaves_the_core_snapshot_in_place() -> None:
    with patch.object(box_pressure_evidence, "ticket_evidence", return_value=""):
        snapshot = box_memory_snapshot(_memory_report())

    assert snapshot.startswith(CORE_SNAPSHOT_HEADING)

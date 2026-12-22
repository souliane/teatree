"""Both span recorders ask the overlay's guard whether this ledger may write into the span folder."""

import json
import os
from collections.abc import Callable
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import pytest
from django.core.exceptions import ImproperlyConfigured

from teatree.box_probe import telemetry_ledger
from teatree.core.overlay_loader import get_overlay
from teatree.core.telemetry.admission import LifecycleEvent, LocalSpanRecorder
from teatree.loop.self_improve.detectors.base import ActionRung, DetectorReport


def _issue() -> DetectorReport:
    return DetectorReport(
        detector="dispatch_gap",
        dedup_key="dispatch_gap::ledger-probe",
        state_hash="ledger-probe",
        severity="warn",
        max_rung=ActionRung.STATUSLINE,
        summary="ledger probe",
        payload={"kind": "dispatch_gap", "cause": "unknown"},
    )


def _emit_issue() -> None:
    LocalSpanRecorder.record_factory_issue(_issue())


def _emit_event() -> None:
    LocalSpanRecorder.record_lifecycle_event(LifecycleEvent(kind="task.claimed", entity_id=1))


EMITTERS = pytest.mark.parametrize(("emit", "prefix"), [(_emit_issue, "factory"), (_emit_event, "lifecycle")])


@pytest.fixture
def span_folder() -> Path:
    with TemporaryDirectory() as registry, patch.dict(os.environ, {"T3_LOOP_REGISTRY_DIR": registry}):
        yield Path(registry) / "otel"


def _spans(folder: Path, prefix: str) -> list[dict]:
    return [json.loads(line) for file in folder.glob(f"{prefix}-*.jsonl") for line in file.read_text().splitlines()]


@EMITTERS
def test_a_ledger_the_guard_calls_foreign_writes_no_span(
    emit: Callable[[], None], prefix: str, span_folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[Path] = []
    monkeypatch.setattr(get_overlay("t3-teatree"), "leaks_into_live_spans", lambda folder: seen.append(folder) or True)

    emit()

    assert seen == [span_folder]
    assert _spans(span_folder, prefix) == []


@EMITTERS
def test_a_ledger_the_guard_clears_writes_its_span(
    emit: Callable[[], None], prefix: str, span_folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_overlay("t3-teatree"), "leaks_into_live_spans", lambda _folder: False)

    emit()

    assert len(_spans(span_folder, prefix)) == 1


@EMITTERS
def test_with_no_guard_the_span_is_written_as_core_does(
    emit: Callable[[], None], prefix: str, span_folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_overlay("t3-teatree"), "leaks_into_live_spans", None)

    emit()

    assert len(_spans(span_folder, prefix)) == 1


@EMITTERS
def test_a_registry_that_cannot_be_read_writes_no_span_because_the_ledger_cannot_be_judged(
    emit: Callable[[], None], prefix: str, span_folder: Path
) -> None:
    with patch("teatree.core.overlay_loader.get_all_overlays", side_effect=ImproperlyConfigured("broken")):
        emit()

    assert _spans(span_folder, prefix) == []


def test_the_overlay_guard_is_the_ledger_modules_check() -> None:
    with patch.object(telemetry_ledger, "leaks_into_live_spans", return_value=True) as check:
        assert get_overlay("t3-teatree").leaks_into_live_spans(Path("/probe")) is True

    check.assert_called_once_with(Path("/probe"))

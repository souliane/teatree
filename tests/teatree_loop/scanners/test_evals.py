"""The evals scanner queues its task on the cadence, and at once when the running image commit has no full run."""

from unittest.mock import MagicMock, patch

from django.test import TestCase

from teatree.core.models import EvalRunRecord
from teatree.loop.scanners.base import ScanSignal
from teatree.loop.scanners.evals import NEW_COMMIT_TRIGGER, EvalsScanner, commit_has_no_full_run
from teatree.token_report import EvalReserveDecision

_SCANNER = "teatree.loop.scanners.evals"
_SHA = "c" * 40


class CommitHasNoFullRunTestCase(TestCase):
    def test_a_source_checkout_never_asks_for_a_commit_run(self) -> None:
        with patch(f"{_SCANNER}.current_generation", return_value=""):
            assert commit_has_no_full_run() is False

    def test_an_image_commit_with_no_full_run_asks_for_one(self) -> None:
        EvalRunRecord.objects.create(model="m", suite=f"{EvalRunRecord.LOCAL_SUITE_PREFIX}1", git_sha=_SHA)
        with patch(f"{_SCANNER}.current_generation", return_value=_SHA):
            assert commit_has_no_full_run() is True

    def test_a_started_full_run_even_unfinished_stops_the_asking(self) -> None:
        EvalRunRecord.objects.create(model="m", suite=f"{EvalRunRecord.FULL_SUITE_PREFIX}1", git_sha=_SHA)
        with patch(f"{_SCANNER}.current_generation", return_value=_SHA):
            assert commit_has_no_full_run() is False


class NewCommitTriggerTestCase(TestCase):
    def _scan(self, *, unmeasured: bool, in_flight: bool = False) -> tuple[list[ScanSignal], MagicMock]:
        cadence = MagicMock()
        cadence.gate.return_value = (None, [ScanSignal(kind="evals.not_due", summary="cadence has not elapsed")])
        cadence.in_flight_exists.return_value = in_flight
        cadence.handover.side_effect = lambda _task, queued, **_: [queued]
        scanner = EvalsScanner(
            overlay_name="acme",
            paid_route_open=lambda: False,
            reserve_met=lambda: EvalReserveDecision(met=True),
            commit_unmeasured=lambda: unmeasured,
        )
        with patch(f"{_SCANNER}.PhaseCadence", return_value=cadence):
            return scanner.scan(), cadence

    def test_an_unmeasured_commit_queues_the_task_inside_the_cadence(self) -> None:
        signals, cadence = self._scan(unmeasured=True)

        cadence.queue_task.assert_called_once()
        assert [(s.kind, s.payload["trigger"]) for s in signals] == [("evals.queued", NEW_COMMIT_TRIGGER)]

    def test_a_measured_commit_waits_for_the_cadence(self) -> None:
        signals, cadence = self._scan(unmeasured=False)

        cadence.queue_task.assert_not_called()
        assert [s.kind for s in signals] == ["evals.not_due"]

    def test_a_task_already_in_flight_is_never_doubled(self) -> None:
        _, cadence = self._scan(unmeasured=True, in_flight=True)

        cadence.queue_task.assert_not_called()

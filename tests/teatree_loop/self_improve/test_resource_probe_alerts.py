import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.test import TestCase

from teatree.core.factory.report import ReportKind
from teatree.core.models import KnownIssue, SelfImproveFiring
from teatree.loop.scanners import resource_pressure
from teatree.loop.scanners.resource_pressure import ResourceReading
from teatree.loop.self_improve.detectors.base import ActionRung, DetectorReport
from teatree.loop.self_improve.detectors.pressure_incident import PressureIncidentDetector
from teatree.loop.self_improve.schedule import DeliveryRoutes, run_tier


class ResourceProbeAlertTests(TestCase):
    def test_inert_ram_retries_deduplicates_and_recurs(self) -> None:
        with (
            TemporaryDirectory() as directory,
            patch(
                "teatree.loop.self_improve.detectors.pressure_incident.cgroup_memory_probe_inert", return_value=False
            ),
        ):
            _exercise_ram_alert(Path(directory))

    def test_an_unreadable_disk_retries_owner_delivery_and_recurs_after_recovery(self) -> None:
        deliveries: list[str] = []
        available = False

        def alert(report: DetectorReport, _existing: SelfImproveFiring | None) -> bool:
            deliveries.append(report.dedup_key)
            return available

        routes = DeliveryRoutes(owner_alert=alert, overlay_name="t3-teatree")
        with (
            TemporaryDirectory() as directory,
            patch.object(resource_pressure, "worktree_root", return_value=directory),
            patch.object(resource_pressure, "read_ram_avail_gb", return_value=20.0),
            patch(
                "teatree.loop.self_improve.detectors.pressure_incident.cgroup_memory_probe_inert", return_value=False
            ),
        ):
            detector = PressureIncidentDetector(directory=Path(directory))
            with patch.object(os, "statvfs", side_effect=OSError("cannot read volume")):
                failed = run_tier("cheap", delivery=routes, detectors=[detector])
                finding = KnownIssue.objects.open().get(kind=ReportKind.DISK_UNMEASURED)
                assert directory in finding.summary
                assert len(failed.reports) == 1
                assert failed.reports[0].severity == finding.severity
                assert directory not in failed.reports[0].summary
                assert failed.actions == []
                assert not SelfImproveFiring.objects.exists()
                assert len(deliveries) == 1

                available = True
                sent = run_tier("cheap", delivery=routes, detectors=[detector])
                assert [action.rung for action in sent.actions] == [ActionRung.SLACK]
                assert run_tier("cheap", delivery=routes, detectors=[detector]).actions == []
                assert len(deliveries) == 2

            assert run_tier("cheap", delivery=routes, detectors=[detector]).reports == []
            finding.refresh_from_db()
            assert finding.resolved_at is not None
            assert SelfImproveFiring.objects.get().resolved_at is not None

            with patch.object(os, "statvfs", side_effect=OSError("cannot read volume")):
                recurring = run_tier("cheap", delivery=routes, detectors=[detector])
            assert [action.rung for action in recurring.actions] == [ActionRung.SLACK]
            assert len(deliveries) == 3


def _exercise_ram_alert(tmp_path: Path) -> None:
    reading = ResourceReading(disk_free_gb=100.0, ram_avail_gb=20.0)
    broken = ResourceReading(disk_free_gb=100.0, ram_avail_gb=None)
    detector = PressureIncidentDetector(directory=tmp_path, read_resources=lambda: reading)
    delivered = False
    attempts: list[str] = []

    def alert(report: DetectorReport, _existing: SelfImproveFiring | None) -> bool:
        attempts.append(report.dedup_key)
        return delivered

    routes = DeliveryRoutes(owner_alert=alert, overlay_name="t3-teatree")
    assert run_tier("cheap", delivery=routes, detectors=[detector]).reports == []
    reading = broken
    failed = run_tier("cheap", delivery=routes, detectors=[detector])
    assert len(failed.reports) == 1
    assert failed.reports[0].payload["kind"] == "ram_probe_inert"
    assert failed.actions == []
    assert not SelfImproveFiring.objects.exists()

    delivered = True
    success = run_tier("cheap", delivery=routes, detectors=[detector])
    assert len(success.actions) == 1
    assert success.actions[0].rung == ActionRung.SLACK
    assert run_tier("cheap", delivery=routes, detectors=[detector]).actions == []
    assert len(attempts) == 2

    reading = ResourceReading(disk_free_gb=100.0, ram_avail_gb=20.0)
    assert run_tier("cheap", delivery=routes, detectors=[detector]).reports == []
    assert SelfImproveFiring.objects.get().resolved_at is not None
    reading = broken
    assert len(run_tier("cheap", delivery=routes, detectors=[detector]).actions) == 1
    assert len(attempts) == 3

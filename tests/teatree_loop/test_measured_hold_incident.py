import datetime as dt
from pathlib import Path
from unittest.mock import patch

import pytest

from teatree.core import admission_governor
from teatree.core.admission_pressure import UNREAD_QUOTA, MachineSignal
from teatree.loop.admission import governor_verdict
from teatree.loop.scanners.resource_pressure import ResourceReading
from teatree.loop.self_improve.detectors.pressure_incident import PressureIncidentDetector

MEMORY_STARVED_BOX = MachineSignal(cores=4, load1=7.0, ram_available_gb=3.4)
HELD_TICKS = 41


@pytest.mark.django_db
class TestOneIncidentPerCause:
    def test_a_measured_hold_files_one_measured_host_incident_and_no_load_or_memory_one(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("T3_LOOP_REGISTRY_DIR", str(tmp_path))
        for endpoint in ("OTEL_EXPORTER_OTLP_ENDPOINT", "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"):
            monkeypatch.delenv(endpoint, raising=False)

        with (
            patch("teatree.loop.admission.read_quota_signal", return_value=UNREAD_QUOTA),
            patch("teatree.loop.admission.read_machine_signal", return_value=MEMORY_STARVED_BOX),
            patch.object(admission_governor, "recorded_count", return_value=0),
        ):
            for _ in range(HELD_TICKS):
                governor_verdict()

        detector = PressureIncidentDetector(
            directory=tmp_path / "otel",
            now=lambda: dt.datetime.now(tz=dt.UTC),
            read_resources=lambda: ResourceReading(disk_free_gb=100.0, ram_avail_gb=100.0),
        )
        reports = {report.dedup_key: report for report in detector.detect()}

        assert "pressure_incident::load" not in reports
        assert "pressure_incident::memory" not in reports
        assert "pressure_incident::unknown" not in reports
        assert reports["pressure_incident::measured-host"].payload["count"] == HELD_TICKS

"""A fault that used to be a log line and a hand-made row is one report: claim refused, readings unmeasured."""

import os
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from django.db import OperationalError, connection

from teatree.core import agent_admission
from teatree.core.connector_keys import Connector
from teatree.core.connector_preflight import run_connector_preflight
from teatree.core.factory import report as reporting
from teatree.core.fleet import wire
from teatree.core.management.commands import _pr_control_db
from teatree.core.models import KnownIssue
from teatree.core.overlays.connectors import ConnectorProbe
from teatree.loop.scanners import resource_pressure
from teatree.loop.scanners.resource_pressure import measure_resources
from teatree.loop.self_improve.detectors.pressure_incident import PressureIncidentDetector
from teatree.paths import control_state_dir_in, primary_data_dir
from tests.teatree_core._reporting_surface import Clock, Recorder, open_surface

# ast-grep-ignore: ac-django-no-pytest-django-db
pytestmark = pytest.mark.django_db

_ISSUE = "https://gitlab.com/team/repo/-/issues/{number}"


@pytest.fixture
def surface() -> Iterator[tuple[Clock, Recorder]]:
    yield from open_surface()


def _reported(recorder: Recorder) -> list[tuple[str, str]]:
    return [(event["tags"]["kind"], event["contexts"]["factory"]["subject"]) for event in recorder.events]


class TestAClaimThatIsRefusedIsOneCriticalReportPerRepository:
    def test_five_issues_of_one_repository_with_no_local_clone_are_one_event_one_row_and_no_card(
        self, surface: tuple[Clock, Recorder]
    ) -> None:
        _clock, recorder = surface

        with (
            patch.object(wire, "resolve_claim_repo", return_value=""),
            patch("teatree.core.notify.notify_user") as card,
        ):
            claims = [wire.acquire_issue_claim(_ISSUE.format(number=number)) for number in range(5)]

        assert claims == [None] * 5
        assert _reported(recorder) == [("claim_refused", "team/repo")]
        row = KnownIssue.objects.get(fingerprint="claim_refused:team/repo")
        assert row.severity == KnownIssue.Severity.CRITICAL
        assert "Create the local clone for team/repo" in row.summary
        card.assert_not_called()

    def test_a_claim_that_later_succeeds_resolves_the_row(self, surface: tuple[Clock, Recorder]) -> None:
        with patch.object(wire, "resolve_claim_repo", return_value=""):
            wire.acquire_issue_claim(_ISSUE.format(number=1))
        won = MagicMock()

        with (
            patch.object(wire, "resolve_claim_repo", return_value="/clones/repo"),
            patch.object(wire, "forge_write_env", return_value={}),
            patch.object(wire.claim, "acquire", return_value=won),
        ):
            assert wire.acquire_issue_claim(_ISSUE.format(number=1)) is won

        assert KnownIssue.objects.get(fingerprint="claim_refused:team/repo").resolved_at is not None


class TestAReadingThatCannotBeMeasuredIsOneErrorReport:
    def test_an_admission_probe_that_raises_is_one_report_and_the_safe_verdict(
        self, surface: tuple[Clock, Recorder]
    ) -> None:
        _clock, recorder = surface

        with patch.object(agent_admission, "headless_admission_status", side_effect=RuntimeError("unreadable")):
            verdicts = [agent_admission.agent_admission_verdict() for _ in range(20)]

        assert {verdict.expensive_denied for verdict in verdicts} == {
            "admission unmeasured (probe raised RuntimeError)"
        }
        assert _reported(recorder) == [("admission_unmeasured", "headless")]
        assert KnownIssue.objects.get(fingerprint="admission_unmeasured:headless").severity == KnownIssue.Severity.ERROR

    def test_a_readable_ancestor_avoids_a_notice_for_an_uncreated_checkout(
        self, surface: tuple[Clock, Recorder], tmp_path: Path
    ) -> None:
        _clock, recorder = surface
        with patch.object(resource_pressure, "worktree_root", return_value=str(tmp_path / "uncreated")):
            reading = measure_resources()

        assert reading.disk_answered_by == str(tmp_path)
        assert reading.disk_free_gb is not None
        assert not KnownIssue.objects.open().exists()
        assert _reported(recorder) == []

    def test_an_unreadable_volume_has_one_notice_across_fallbacks_and_the_detector(
        self, surface: tuple[Clock, Recorder], tmp_path: Path
    ) -> None:
        _clock, recorder = surface
        root = str(tmp_path / "checkout")
        with (
            patch.object(resource_pressure, "worktree_root", return_value=root),
            patch.object(os, "statvfs", side_effect=OSError("volume unavailable")),
        ):
            assert measure_resources().disk_probe_inert
            reports = PressureIncidentDetector(directory=tmp_path).detect()

        assert _reported(recorder) == [("disk_unmeasured", root)]
        row = KnownIssue.objects.open().get()
        assert row.fingerprint == f"disk_unmeasured:{root}"
        assert "Effect:" in row.summary
        assert "Fix:" in row.summary
        delivery = [report for report in reports if report.payload.get("kind") == "disk_probe_inert"]
        assert len(delivery) == 1
        assert delivery[0].payload["requires_delivery"] is True
        assert delivery[0].severity == row.severity

        with patch.object(resource_pressure, "worktree_root", return_value=root):
            assert measure_resources().disk_answered_by == str(tmp_path)
        assert not KnownIssue.objects.open().exists()


class TestTheReachNotice:
    @pytest.mark.parametrize(
        "kind",
        [
            reporting.ReportKind.FORGE_PR_UNREADABLE,
            reporting.ReportKind.FORGE_PR_AUTHORING_UNAVAILABLE,
            reporting.ReportKind.DISK_UNMEASURED,
        ],
    )
    def test_only_a_new_outage_announces_across_invocations_and_exit(
        self, surface: tuple[Clock, Recorder], kind: reporting.ReportKind
    ) -> None:
        clock, recorder = surface
        subject = "example"
        fingerprint = reporting.row_fingerprint(kind, subject)

        for _ in range(2):
            with patch.object(reporting, "_STATE", reporting._State(limiter=reporting.Limiter(clock=clock))):
                reporting.report(kind, subject=subject)
                reporting.report(kind, subject=subject)
                reporting.flush_summaries()

        notice = KnownIssue.objects.open().get(fingerprint=fingerprint)
        assert len(recorder.events) == 1
        assert _reported(recorder) == [(kind, subject)]

        with patch.object(reporting, "_STATE", reporting._State(limiter=reporting.Limiter(clock=clock))):
            reporting.report(kind, subject=subject)
            reporting.clear(kind, subject=subject)
            notice.refresh_from_db()
            assert notice.resolved_at is not None
            reporting.report(kind, subject=subject)
            reporting.flush_summaries()

        assert KnownIssue.objects.open().get(fingerprint=fingerprint).pk == notice.pk
        assert len(recorder.events) == 2
        assert _reported(recorder) == [(kind, subject)] * 2

    @pytest.mark.parametrize("connector", [Connector.FORGE, Connector.MESSENGER])
    def test_an_inconclusive_connector_has_one_explained_notice_until_it_answers(
        self, surface: tuple[Clock, Recorder], connector: Connector
    ) -> None:
        overlay = MagicMock()
        overlay.connector_preflight.return_value = [ConnectorProbe(connector, lambda: False)]
        with patch("teatree.core.connector_preflight.get_all_overlays", return_value={"example": overlay}):
            run_connector_preflight()
            run_connector_preflight()

            row = KnownIssue.objects.open().get()
            assert str(connector) in row.summary
            assert "Effect:" in row.summary
            assert "Fix:" in row.summary

            overlay.connector_preflight.return_value = [ConnectorProbe(connector, lambda: None)]
            run_connector_preflight()
        assert not KnownIssue.objects.open().exists()

    def test_control_database_connect_failure_is_one_notice_until_the_connection_returns(
        self, surface: tuple[Clock, Recorder], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _clock, recorder = surface
        monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
        with patch.object(_pr_control_db, "connection") as connection:
            connection.ensure_connection.side_effect = OperationalError("cannot connect")
            assert _pr_control_db.unreachable_control_db_reason() is not None
            assert _pr_control_db.unreachable_control_db_reason() is not None

            row = KnownIssue.objects.open().get()
            assert "Effect:" in row.summary
            assert "Fix:" in row.summary
            assert len(_reported(recorder)) == 1

            connection.ensure_connection.side_effect = None
            assert _pr_control_db.unreachable_control_db_reason() is None
        assert not KnownIssue.objects.open().exists()

    def test_control_database_outage_announces_once_across_cli_invocations_and_rearms_after_recovery(
        self,
        surface: tuple[Clock, Recorder],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        clock, recorder = surface
        monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
        for _ in range(2):
            with (
                patch.object(reporting, "_STATE", reporting._State(limiter=reporting.Limiter(clock=clock))),
                patch.object(connection, "ensure_connection", side_effect=OperationalError("control DB offline")),
            ):
                assert _pr_control_db.unreachable_control_db_reason() is not None

        console = capsys.readouterr().err
        assert console.count("The control database could not be opened") == 1
        assert "Effect:" in console
        assert "Fix:" in console
        assert _reported(recorder) == [("control_db_unreachable", "")]

        with patch.object(KnownIssue.objects, "resolve_fingerprint", side_effect=OperationalError("registry offline")):
            assert _pr_control_db.unreachable_control_db_reason() is None
        with (
            patch.object(reporting, "_STATE", reporting._State(limiter=reporting.Limiter(clock=clock))),
            patch.object(connection, "ensure_connection", side_effect=OperationalError("control DB offline again")),
        ):
            assert _pr_control_db.unreachable_control_db_reason() is not None
        assert capsys.readouterr().err.count("The control database could not be opened") == 1
        assert _reported(recorder) == [("control_db_unreachable", "")] * 2

    def test_a_control_database_outage_is_announced_when_the_marker_directory_is_obstructed(
        self,
        surface: tuple[Clock, Recorder],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _clock, recorder = surface
        monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
        state = control_state_dir_in(primary_data_dir(os.environ), env=os.environ)
        state.mkdir(parents=True, exist_ok=True)
        (state / "reporting").write_text("obstruction")

        with patch.object(connection, "ensure_connection", side_effect=OperationalError("control DB offline")):
            assert _pr_control_db.unreachable_control_db_reason() is not None

        assert capsys.readouterr().err.count("The control database could not be opened") == 1
        assert _reported(recorder) == [("control_db_unreachable", "")]

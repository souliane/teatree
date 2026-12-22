"""The forge-events doctor check: dead letters per forge, a stale backlog, and the GitHub App's unconfirmed reach."""

import inspect
import io
import os
import subprocess
import sys
from contextlib import redirect_stdout
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from django.db import OperationalError
from django.test import TestCase

from teatree.cli.doctor import run_checks
from teatree.cli.doctor.checks_forge_events import check_forge_events
from teatree.core.intake.forge_ingest_metrics import ForgeIngestMetrics
from teatree.core.models import GitHubAppInstallation, IncomingEvent

NOW = datetime(2026, 10, 31, 12, tzinfo=UTC)


def run_check() -> tuple[bool, str]:
    output = io.StringIO()
    with redirect_stdout(output):
        ok = check_forge_events()
    return ok, output.getvalue()


class ForgeEventsCheckTestCase(TestCase):
    def setUp(self) -> None:
        self.enterContext(patch("django.utils.timezone.now", return_value=NOW))

    @staticmethod
    def row(**fields: object) -> IncomingEvent:
        defaults = {
            "source": "gitlab",
            "received_at": NOW,
            "idempotency_key": f"gitlab:{IncomingEvent.objects.count()}",
        }
        return IncomingEvent.objects.create(**(defaults | fields))


class TestHealthy(ForgeEventsCheckTestCase):
    def test_nothing_to_report_is_silent_and_ok(self) -> None:
        assert run_check() == (True, "")

    def test_a_recent_backlog_and_the_exact_fifteen_minute_bound_are_not_findings(self) -> None:
        self.row(received_at=NOW - timedelta(minutes=15))

        assert run_check() == (True, "")

    def test_a_non_forge_row_does_not_report_a_forge_fault(self) -> None:
        self.row(source="slack", dead_lettered_at=NOW)
        self.row(source="slack", received_at=NOW - timedelta(hours=3))

        assert run_check() == (True, "")


class TestFindings(ForgeEventsCheckTestCase):
    def test_a_dead_letter_is_a_failure_that_names_each_forge(self) -> None:
        self.row(dead_lettered_at=NOW)
        self.row(dead_lettered_at=NOW)
        self.row(source="github", dead_lettered_at=NOW)

        ok, output = run_check()

        assert ok is False
        assert output.startswith("FAIL")
        assert "3 forge delivery row(s) (github 1, gitlab 2)" in output

    def test_a_gitlab_backlog_older_than_fifteen_minutes_is_a_warning_naming_its_age(self) -> None:
        self.row(received_at=NOW - timedelta(minutes=16))

        ok, output = run_check()

        assert ok is True
        assert output.startswith("WARN")
        assert "16m" in output

    def test_a_dead_letter_and_a_cooldown_backlog_are_both_reported(self) -> None:
        self.row(dead_lettered_at=NOW)
        self.row(received_at=NOW - timedelta(hours=1), next_retry_at=NOW + timedelta(minutes=3))

        ok, output = run_check()

        assert ok is False
        assert [line.split()[0] for line in output.splitlines()] == ["FAIL", "WARN"]
        assert "60m" in output

    def test_github_app_repositories_awaiting_confirmation_and_suspended_installations_are_warnings(self) -> None:
        installation = GitHubAppInstallation.objects.create(app_id=1, installation_id=11, suspended_at=NOW)
        installation.add_pending([101, 102])

        ok, output = run_check()

        assert ok is True
        assert [line.split()[0] for line in output.splitlines()] == ["WARN", "WARN"]
        assert "2 repository row(s) reached by the GitHub App await confirmation" in output
        assert "`github_app confirm-repos`" in output
        assert "1 GitHub App installation(s) suspended" in output


class TestUnreadable(ForgeEventsCheckTestCase):
    def test_an_unreadable_store_is_reported_unverified_and_never_read_as_healthy(self) -> None:
        with patch.object(ForgeIngestMetrics, "read", side_effect=OperationalError("no such table")):
            ok, output = run_check()

        assert ok is True
        assert output.startswith("WARN")
        assert "UNVERIFIED" in output


def test_the_check_is_part_of_the_doctor_run() -> None:
    assert "check_forge_events()" in inspect.getsource(run_checks.run_doctor_checks)


def test_the_event_check_imports_before_any_django_app_is_loaded(tmp_path: Path) -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            (
                "from django.apps import apps; assert not apps.ready; "
                "import teatree.cli.doctor.checks_forge_events; assert not apps.ready"
            ),
        ],
        check=False,
        capture_output=True,
        text=True,
        env=os.environ | {"XDG_DATA_HOME": str(tmp_path / "cold-private-data")},
        timeout=60,
    )

    assert result.returncode == 0, result.stderr[-400:]

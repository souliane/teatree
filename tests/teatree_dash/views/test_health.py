"""The health page renders the four bands and the fail-open red banner."""
# test-path: cross-cutting — a dashboard view read through the HTTP client; its imports are the core rows it seeds.

import re
from collections.abc import Callable
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import DatabaseError, connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from teatree.core.modelkit.loop_run_registry import LOOP_RUN_KINDS
from teatree.core.modelkit.loop_runs import loop_run_leases
from teatree.core.models import LoopLease, Task
from teatree.types import AskerLevel
from tests._backup_artifacts import write_backup_artifact
from tests._control_storage import volume_sample
from tests.teatree_core.test_loop_lane import waiting
from tests.teatree_dash.ac_markup import badges
from tests.teatree_dash.staff_testcase import StaffDashboardTestCase as TestCase

_NON_LOOPBACK = "203.0.113.7"


class HealthPageTestCase(TestCase):
    def test_pool_counts_on_both_routes_fit_the_query_budget(self) -> None:
        now = timezone.now()
        coding, review, sweep, coordinator = [
            waiting(phase) for phase in ("coding", "reviewing", "evals", "coordinating")
        ]
        Task.objects.filter(pk__in=[coding.pk, review.pk, sweep.pk]).update(
            status=Task.Status.CLAIMED, claimed_at=now, lease_expires_at=now + timedelta(minutes=5)
        )
        Task.objects.filter(pk=coordinator.pk).update(admitted_at=now, slack_origin={"asker_level": AskerLevel.ADMIN})
        assert LoopLease.objects.acquire(loop_run_leases()["evals"], owner="test-eval", lease_seconds=600)

        for route, budget in (("dash:health", 29), ("dash:health_bands", 26)):
            with self.subTest(route=route):
                cache.clear()
                with CaptureQueriesContext(connection) as queries:
                    body = self.client.get(reverse(route)).content.decode()
                assert len(queries) <= budget
                assert re.search(r"Ticket and review places</dt>\s*<dd><code>2</code> occupied", body)
                assert re.search(rf"Loop places</dt>\s*<dd><code>1/{len(LOOP_RUN_KINDS)}</code> occupied", body)
                assert re.search(r"Coordinator place</dt>\s*<dd><code>1/1</code> occupied", body)

    def test_health_page_renders_bands(self) -> None:
        resp = self.client.get(reverse("dash:health"))
        assert resp.status_code == 200
        body = resp.content.decode()
        # The verdict is the page's heading and its badge; the bands keep their headings.
        assert badges(body.split('id="verdict"', 1)[1].split("</p>", 1)[0])
        assert re.search(r"<h1>(Everything is fine|\d+ things? needs? attention)</h1>", body)
        assert "Loops" in body
        assert "Capacity" in body
        assert "Mode" in body

    def test_bands_partial_renders(self) -> None:
        resp = self.client.get(reverse("dash:health_bands"))
        assert resp.status_code == 200
        body = resp.content.decode()
        assert badges(body.split('id="verdict"', 1)[1].split("</p>", 1)[0])
        assert re.search(r"<h1>(Everything is fine|\d+ things? needs? attention)</h1>", body)
        for place in ("Ticket and review places", "Loop places", "Coordinator place"):
            assert place in body

    def test_control_database_health_reports_the_last_good_backup_and_staleness(self) -> None:
        backup = write_backup_artifact(timedelta(hours=48))
        write_backup_artifact(timedelta(hours=1)).write_bytes(b"")

        with volume_sample(connection, free_kib=2 * 1024 * 1024):
            response = self.client.get(reverse("dash:health_bands"))

        assert response.status_code == 200
        body = response.content.decode()
        row = re.search(r'<p id="control-db-backup" [^>]+>([^<]+)</p>', body)
        assert row is not None
        assert f"Last good backup · 48 h, {backup.stat().st_size} bytes · Stale" in row[1]
        assert "Check the db_backup loop" in row[1]
        maintenance = re.search(r'<p id="control-db-maintenance">([^<]+)</p>', body)
        assert maintenance is not None
        assert re.search(
            r"database size \d+ KiB, server data volume free 2048 MiB, last table vacuum \S+", maintenance[1]
        )

    def test_an_unreadable_volume_has_an_action_even_with_vacuum_statistics(self) -> None:
        write_backup_artifact(timedelta(hours=1))

        response = self.client.get(reverse("dash:health_bands"))

        maintenance = re.search(r'<p id="control-db-maintenance" [^>]+>([^<]+)</p>', response.content.decode())
        assert maintenance is not None
        assert re.search(r"server data volume free unavailable, last table vacuum \S+", maintenance[1])
        assert "Check PostgreSQL storage and cleanup statistics." in maintenance[1]

    def test_unavailable_database_maintenance_has_an_action_even_with_a_fresh_backup(self) -> None:
        write_backup_artifact(timedelta(hours=1))

        def fail_maintenance_query(execute: Callable[..., object], sql: str, *query_arguments: object) -> object:
            if "FROM pg_stat_user_tables" in sql:
                raise DatabaseError
            return execute(sql, *query_arguments)

        with connection.execute_wrapper(fail_maintenance_query):
            response = self.client.get(reverse("dash:health_bands"))

        assert response.status_code == 200
        body = response.content.decode()
        assert "Last good backup · 1 h" in body
        assert "Stale" not in body
        maintenance = re.search(r'<p id="control-db-maintenance" [^>]+>([^<]+)</p>', body)
        assert maintenance is not None
        assert "vacuum statistics unavailable" in maintenance[1]
        assert "Check PostgreSQL storage and cleanup statistics." in maintenance[1]


class HealthAccessGateTestCase(TestCase):
    """The health page and its bands partial require an operator session."""

    def test_off_loopback_anonymous_health_page_is_refused(self) -> None:
        self.client.logout()
        resp = self.client.get(reverse("dash:health"), REMOTE_ADDR=_NON_LOOPBACK)
        assert resp.status_code == 302
        assert "Start smoke test" not in resp.content.decode()

    def test_off_loopback_anonymous_bands_poll_is_refused(self) -> None:
        self.client.logout()
        resp = self.client.get(reverse("dash:health_bands"), REMOTE_ADDR=_NON_LOOPBACK)
        assert resp.status_code == 302

    def test_loopback_health_page_still_serves(self) -> None:
        assert self.client.get(reverse("dash:health")).status_code == 200

    def test_off_loopback_staff_user_passes_the_gate(self) -> None:
        staff = get_user_model().objects.create_user("healthstaff", password="x", is_staff=True)
        self.client.force_login(staff)
        resp = self.client.get(reverse("dash:health"), REMOTE_ADDR=_NON_LOOPBACK)
        assert resp.status_code == 200


class HealthShowsLoopsOnlyAsAFindingTestCase(TestCase):
    def test_a_healthy_fleet_lists_no_loop_table_on_health(self) -> None:
        body = self.client.get(reverse("dash:health")).content.decode()

        assert "cadence (s)" not in body

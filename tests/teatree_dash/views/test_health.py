"""The health page renders the four bands and the fail-open red banner."""
# test-path: cross-cutting — a dashboard view read through the HTTP client; its imports are the core rows it seeds.

import html
import re
from collections.abc import Callable
from datetime import timedelta
from typing import NamedTuple
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import DatabaseError, connection
from django.template.defaultfilters import filesizeformat
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from teatree import paths
from teatree.core.modelkit.loop_run_registry import LOOP_RUN_KINDS
from teatree.core.modelkit.loop_runs import loop_run_leases
from teatree.core.models import LoopLease, Task
from teatree.dash import health_bands
from teatree.types import AskerLevel
from teatree.utils.django_db.backup import BACKUP_DIR_NAMESPACE
from tests._backup_artifacts import plant_unreadable_backup_folder, write_backup_artifact
from tests._control_storage import database_size, last_vacuum, no_volume_sample, volume_sample
from tests.teatree_core.test_loop_lane import waiting
from tests.teatree_dash.ac_markup import badges
from tests.teatree_dash.staff_testcase import StaffDashboardTestCase as TestCase

_NON_LOOPBACK = "203.0.113.7"
_LEFT_OUT = re.compile(r"unavailable|unrecorded|KiB|bytes")


class _DatabasePart(NamedTuple):
    opened: bool
    backup: str
    maintenance: str
    danger: frozenset[str]
    text: str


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

    @staticmethod
    def _size(byte_count: int) -> str:
        return " ".join(filesizeformat(byte_count).split())

    def _database_part(self) -> _DatabasePart:
        body = self.client.get(reverse("dash:health_bands")).content.decode()
        part = re.search(
            r'<details class="dash-details"( open)? data-test="control-database">(.*?)</details>', body, re.DOTALL
        )
        assert part is not None
        paragraphs = re.findall(
            r'<p id="(control-db-backup|control-db-maintenance)" data-test="control-database-\w+"([^>]*)>([^<]+)</p>',
            part[2],
        )
        assert [paragraph_id for paragraph_id, _, _ in paragraphs] == ["control-db-backup", "control-db-maintenance"]
        sentences = {paragraph_id: " ".join(html.unescape(text).split()) for paragraph_id, _, text in paragraphs}
        return _DatabasePart(
            opened=bool(part[1]),
            backup=sentences["control-db-backup"],
            maintenance=sentences["control-db-maintenance"],
            danger=frozenset(
                paragraph_id for paragraph_id, attributes, _ in paragraphs if attributes == ' class="is-danger"'
            ),
            text=" ".join(re.sub(r"<[^>]+>", " ", part[2]).split()),
        )

    def test_the_database_part_says_its_state_in_plain_sentences_and_stays_closed_when_all_is_well(self) -> None:
        backup = write_backup_artifact(timedelta(hours=1))

        with (
            database_size(connection, kib=18301),
            volume_sample(connection, free_kib=2 * 1024 * 1024),
            last_vacuum(connection, at=timezone.now() - timedelta(hours=3)),
        ):
            part = self._database_part()

        assert not part.opened
        assert part.danger == frozenset()
        assert part.backup == (
            f"The last good backup was made 1 hour ago and takes up {self._size(backup.stat().st_size)}."
        )
        assert part.maintenance == (
            "The database takes 17.9 MB. Its disk has 2.0 GB free. PostgreSQL last cleaned up its tables 3 hours ago."
        )

    def test_a_vacuum_that_was_never_recorded_is_left_out_without_opening_the_part(self) -> None:
        write_backup_artifact(timedelta(hours=1))

        with (
            database_size(connection, kib=18301),
            volume_sample(connection, free_kib=2 * 1024 * 1024),
            last_vacuum(connection, at=None),
        ):
            part = self._database_part()

        assert not part.opened
        assert part.danger == frozenset()
        assert part.maintenance == "The database takes 17.9 MB. Its disk has 2.0 GB free."
        assert not _LEFT_OUT.search(part.text)

    def test_a_stale_backup_opens_the_part_and_says_what_to_do(self) -> None:
        backup = write_backup_artifact(timedelta(hours=48))
        write_backup_artifact(timedelta(hours=1)).write_bytes(b"")

        with volume_sample(connection, free_kib=2 * 1024 * 1024):
            part = self._database_part()

        assert part.opened
        assert part.danger == {"control-db-backup"}
        assert part.backup == (
            f"The last good backup was made 2 days ago and takes up {self._size(backup.stat().st_size)}. "
            "That is too old. Check the db_backup loop for errors and run a backup."
        )

    def test_no_backup_opens_the_part_and_says_so(self) -> None:
        with volume_sample(connection, free_kib=2 * 1024 * 1024):
            part = self._database_part()

        assert part.opened
        assert part.danger == {"control-db-backup"}
        assert part.backup == "No good backup was found. Check the db_backup loop for errors and run a backup."

    def test_an_unreadable_backup_folder_is_said_as_a_failure_not_as_a_missing_backup(self) -> None:
        plant_unreadable_backup_folder(paths.DATA_DIR)

        with volume_sample(connection, free_kib=2 * 1024 * 1024):
            part = self._database_part()

        cause = f"[Errno 17] File exists: '{paths.DATA_DIR / BACKUP_DIR_NAMESPACE}'"
        assert part.opened
        assert part.danger == {"control-db-backup"}
        assert part.backup == (
            f"TeaTree cannot read the backups ({cause}). Check the db_backup loop for errors and run a backup."
        )

    def test_a_crashed_database_reader_says_the_database_cannot_be_read_not_that_a_backup_is_missing(self) -> None:
        with patch.object(health_bands, "read_control_database_health", side_effect=RuntimeError("boom")):
            part = self._database_part()

        assert part.opened
        assert part.danger == {"control-db-backup", "control-db-maintenance"}
        assert part.backup == (
            "TeaTree cannot read the state of the database. Check the db_backup loop for errors and run a backup."
        )
        assert part.maintenance == (
            "TeaTree cannot read the database's storage figures. Check PostgreSQL storage and cleanup statistics."
        )
        assert not _LEFT_OUT.search(part.text)

    def test_a_missing_volume_sample_is_left_out_and_keeps_the_part_closed(self) -> None:
        write_backup_artifact(timedelta(hours=1))

        with (
            database_size(connection, kib=18301),
            no_volume_sample(connection),
            last_vacuum(connection, at=timezone.now() - timedelta(hours=3)),
        ):
            part = self._database_part()

        assert not part.opened
        assert part.danger == frozenset()
        assert part.maintenance == "The database takes 17.9 MB. PostgreSQL last cleaned up its tables 3 hours ago."
        assert not _LEFT_OUT.search(part.text)

    def test_a_failed_server_read_leaves_the_size_out_says_so_and_opens_the_part_with_an_action(self) -> None:
        write_backup_artifact(timedelta(hours=1))

        def fail_size_query(execute: Callable[..., object], sql: str, *query_arguments: object) -> object:
            if "pg_database_size" in sql:
                raise DatabaseError
            return execute(sql, *query_arguments)

        with connection.execute_wrapper(fail_size_query):
            part = self._database_part()

        assert part.opened
        assert part.danger == {"control-db-maintenance"}
        assert part.maintenance == (
            "TeaTree cannot read how much space the database takes. "
            "TeaTree cannot read how much disk is free. "
            "TeaTree cannot read when PostgreSQL last cleaned up its tables. "
            "Check PostgreSQL storage and cleanup statistics."
        )
        assert "bytes" not in part.text

    def test_a_failed_volume_read_is_left_out_and_opens_the_part_with_an_action(self) -> None:
        write_backup_artifact(timedelta(hours=1))

        def fail_volume_query(execute: Callable[..., object], sql: str, *query_arguments: object) -> object:
            if "pg_read_file" in sql:
                raise DatabaseError
            return execute(sql, *query_arguments)

        with (
            database_size(connection, kib=18301),
            last_vacuum(connection, at=timezone.now() - timedelta(hours=3)),
            connection.execute_wrapper(fail_volume_query),
        ):
            part = self._database_part()

        assert part.opened
        assert part.danger == {"control-db-maintenance"}
        assert part.maintenance == (
            "The database takes 17.9 MB. TeaTree cannot read how much disk is free. "
            "PostgreSQL last cleaned up its tables 3 hours ago. Check PostgreSQL storage and cleanup statistics."
        )

    def test_unreadable_vacuum_statistics_are_left_out_and_open_the_part_with_an_action(self) -> None:
        write_backup_artifact(timedelta(hours=1))

        def fail_maintenance_query(execute: Callable[..., object], sql: str, *query_arguments: object) -> object:
            if "FROM pg_stat_user_tables" in sql:
                raise DatabaseError
            return execute(sql, *query_arguments)

        with (
            database_size(connection, kib=18301),
            volume_sample(connection, free_kib=2 * 1024 * 1024),
            connection.execute_wrapper(fail_maintenance_query),
        ):
            part = self._database_part()

        assert part.opened
        assert part.danger == {"control-db-maintenance"}
        assert part.maintenance == (
            "The database takes 17.9 MB. Its disk has 2.0 GB free. "
            "TeaTree cannot read when PostgreSQL last cleaned up its tables. "
            "Check PostgreSQL storage and cleanup statistics."
        )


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

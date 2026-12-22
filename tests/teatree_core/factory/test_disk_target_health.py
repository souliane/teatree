"""A disk still under its free-space target after a full reclaim cycle is a named WARNING row, never silent."""

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.test import TestCase
from django.utils import timezone

from teatree.core.cleanup.reclaim_pressure import DISK_FREE_TARGET_GB
from teatree.core.factory import operational_health
from teatree.core.factory.disk_target_health import disk_target_signals
from teatree.core.factory.operational_health import reconcile_health
from teatree.core.models.known_issue import KnownIssue
from teatree.core.models.resource_pressure_marker import ResourcePressureMarker

# ast-grep-ignore: ac-django-no-pytest-django-db
pytestmark = pytest.mark.django_db


def _marker(*, free_gb: float | None, cycle_done: bool) -> None:
    marker = ResourcePressureMarker.load()
    marker.last_disk_free_gb = free_gb
    marker.last_freed_at = timezone.now() - timedelta(minutes=5) if cycle_done else None
    marker.disk_reclaim_cursor = 4
    marker.disk_reclaim_worktree_cursor = 120
    marker.save(
        update_fields=["last_disk_free_gb", "last_freed_at", "disk_reclaim_cursor", "disk_reclaim_worktree_cursor"]
    )


def _reconcile() -> None:
    with patch.object(operational_health, "_COLLECTORS", (disk_target_signals,)):
        reconcile_health()


class DiskBelowTargetHealthTests(TestCase):
    def test_a_full_cycle_that_left_the_disk_under_the_target_opens_one_warning_row(self) -> None:
        _marker(free_gb=40.0, cycle_done=True)

        _reconcile()
        _reconcile()

        row = KnownIssue.objects.open().get(kind="disk_below_target")
        assert row.severity == KnownIssue.Severity.WARNING
        assert f"disk 40.0 GB free, target {DISK_FREE_TARGET_GB:.0f} GB" in row.summary
        assert "ladder step 4, worktree cursor 120" in row.summary

    def test_the_row_resolves_once_the_target_is_reached(self) -> None:
        _marker(free_gb=40.0, cycle_done=True)
        _reconcile()
        _marker(free_gb=105.0, cycle_done=True)

        _reconcile()

        assert not KnownIssue.objects.open().filter(kind="disk_below_target").exists()

    def test_a_first_cycle_still_running_raises_nothing(self) -> None:
        _marker(free_gb=40.0, cycle_done=False)

        assert disk_target_signals().signals == ()

    def test_an_unmeasured_disk_raises_nothing(self) -> None:
        _marker(free_gb=None, cycle_done=True)

        assert disk_target_signals().signals == ()

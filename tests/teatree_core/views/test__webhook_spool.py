"""views._webhook_spool: a verified delivery the DB could not take is queued durably, once per delivery."""

import json
import os
import stat
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, current_thread
from unittest.mock import patch

import pytest
from django.test import SimpleTestCase, override_settings

from teatree.core.views import _webhook_spool


class TestSpool(SimpleTestCase):
    def setUp(self) -> None:
        directory = TemporaryDirectory(prefix="t3-spool-")
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name) / "spool"
        self.enterContext(override_settings(WEBHOOK_SPOOL_DIR=str(self.directory)))

    def test_a_spooled_record_is_one_complete_json_file_with_no_temporary_left_behind(self) -> None:
        assert _webhook_spool.spool("github:d-1", {"source": "github", "idempotency_key": "github:d-1"})

        [queued] = _webhook_spool.pending(10)
        assert json.loads(queued.read_text()) == {"source": "github", "idempotency_key": "github:d-1"}
        assert sorted(path.name for path in self.directory.iterdir()) == [queued.name]
        assert self.directory.stat().st_mode & 0o777 == 0o700

    def test_a_duplicate_delivery_maps_to_the_same_file(self) -> None:
        assert _webhook_spool.spool("github:d-1", {"n": 1})
        assert _webhook_spool.spool("github:d-1", {"n": 2})

        [queued] = _webhook_spool.pending(10)
        assert json.loads(queued.read_text()) == {"n": 1}

    def test_overlapping_writers_preserve_the_first_acknowledged_record(self) -> None:
        syncing, release = Event(), Event()
        sync = os.fsync

        def pause_first_sync(fd: int) -> None:
            if current_thread().name.startswith("first") and not syncing.is_set():
                syncing.set()
                assert release.wait(5)
            sync(fd)

        with (
            ThreadPoolExecutor(thread_name_prefix="first") as first,
            ThreadPoolExecutor() as retry,
            patch.object(os, "fsync", side_effect=pause_first_sync),
        ):
            original = first.submit(_webhook_spool.spool, "github:d-1", {"version": 1})
            try:
                assert syncing.wait(5)
                duplicate = retry.submit(_webhook_spool.spool, "github:d-1", {"version": 2})
                try:
                    duplicate.result(timeout=0.5)
                except TimeoutError:
                    first_version = 1
                else:
                    first_version = 2
            finally:
                release.set()
            assert original.result()
            assert duplicate.result()

        [queued] = _webhook_spool.pending(10)
        assert json.loads(queued.read_text()) == {"version": first_version}

    def test_distinct_deliveries_queue_oldest_first_up_to_the_limit(self) -> None:
        for index in range(3):
            assert _webhook_spool.spool(f"github:d-{index}", {"n": index})
        for path in _webhook_spool.pending(10):
            mtime = 1_700_000_000 + json.loads(path.read_text())["n"]
            os.utime(path, (mtime, mtime))

        assert [json.loads(path.read_text())["n"] for path in _webhook_spool.pending(10)] == [0, 1, 2]
        assert len(_webhook_spool.pending(2)) == 2

    def test_an_unwritable_spool_reports_the_delivery_as_not_queued(self) -> None:
        blocker = self.directory.parent / "not-a-directory"
        blocker.write_text("a file where the spool directory should be")

        with self.settings(WEBHOOK_SPOOL_DIR=str(blocker / "spool")):
            assert _webhook_spool.spool("github:d-1", {"n": 1}) is False

    def test_a_retry_waits_for_durable_publication_after_directory_sync_failure(self) -> None:
        sync = os.fsync

        def reject_directory_sync(fd: int) -> None:
            if stat.S_ISDIR(os.fstat(fd).st_mode):
                message = "directory sync failed"
                raise OSError(message)
            sync(fd)

        with patch.object(os, "fsync", side_effect=reject_directory_sync):
            assert not _webhook_spool.spool("github:d-1", {"version": 1})
            assert not _webhook_spool.spool("github:d-1", {"version": 2})

        assert _webhook_spool.spool("github:d-1", {"version": 2})
        [queued] = _webhook_spool.pending(10)
        assert json.loads(queued.read_text()) == {"version": 1}

    def test_a_record_that_is_not_json_serialisable_is_not_queued_and_leaves_no_temporary(self) -> None:
        assert _webhook_spool.spool("github:d-1", {"n": object()}) is False

        assert list(self.directory.iterdir()) == []

    def test_a_missing_spool_directory_has_nothing_pending(self) -> None:
        assert _webhook_spool.pending(10) == []

    def test_a_temporary_file_is_never_pending(self) -> None:
        self.directory.mkdir(parents=True)
        (self.directory / ".incoming-abc.tmp").write_text("{")

        assert _webhook_spool.pending(10) == []

    def test_quarantine_moves_the_file_out_of_the_queue_and_keeps_it(self) -> None:
        assert _webhook_spool.spool("github:d-1", {"n": 1})
        [queued] = _webhook_spool.pending(10)

        with queued.open() as handle:
            assert _webhook_spool.finish(handle, quarantine=True)

        assert _webhook_spool.pending(10) == []
        assert (self.directory / "quarantine" / queued.name).exists()

    def test_repeated_quarantine_keeps_both_versions_of_one_delivery(self) -> None:
        for version in (1, 2):
            assert _webhook_spool.spool("github:d-1", {"version": version})
            [queued] = _webhook_spool.pending(10)
            with queued.open() as handle:
                assert _webhook_spool.finish(handle, quarantine=True)

        assert sorted(
            json.loads(path.read_text())["version"] for path in (self.directory / "quarantine").iterdir()
        ) == [
            1,
            2,
        ]

    def test_a_file_another_drainer_took_between_listing_and_sorting_is_skipped(self) -> None:
        assert _webhook_spool.spool("github:d-1", {"n": 1})
        [queued] = _webhook_spool.pending(10)
        taken = self.directory / ("0" * 64 + ".json")

        with (
            patch.object(Path, "glob", return_value=[taken, queued]),
            patch.object(Path, "is_file", return_value=True),
        ):
            assert _webhook_spool.pending(10) == [queued]

    def test_quarantining_a_file_another_drainer_already_took_is_a_no_op(self) -> None:
        self.directory.mkdir(parents=True)

        with _webhook_spool.open_queued(self.directory / "gone.json") as handle:
            assert handle is None

        assert not (self.directory / "quarantine" / "gone.json").exists()

    def test_a_quarantine_that_fails_is_logged_and_never_raised(self) -> None:
        assert _webhook_spool.spool("github:d-1", {"n": 1})
        [queued] = _webhook_spool.pending(10)

        with (
            patch.object(Path, "replace", side_effect=PermissionError("read-only volume")),
            self.assertLogs(_webhook_spool.logger, level="ERROR") as logs,
            queued.open() as handle,
        ):
            assert not _webhook_spool.finish(handle, quarantine=True)

        assert any(queued.name in line for line in logs.output)
        assert _webhook_spool.pending(10) == [queued]

    def test_a_removal_that_fails_is_logged_and_reported_as_not_removed(self) -> None:
        assert _webhook_spool.spool("github:d-1", {"n": 1})
        [queued] = _webhook_spool.pending(10)

        with (
            patch.object(Path, "unlink", side_effect=PermissionError("read-only volume")),
            self.assertLogs(_webhook_spool.logger, level="ERROR") as logs,
            queued.open() as handle,
        ):
            assert not _webhook_spool.finish(handle)

        assert any(queued.name in line for line in logs.output)

    def test_a_backlog_past_the_warning_size_is_logged_and_still_listed(self) -> None:
        for index in range(3):
            assert _webhook_spool.spool(f"github:d-{index}", {"n": index})

        with (
            patch.object(_webhook_spool, "BACKLOG_WARNING", 2),
            self.assertLogs(_webhook_spool.logger, level="WARNING") as logs,
        ):
            assert len(_webhook_spool.pending(10)) == 3

        assert any("3 files" in line for line in logs.output)

    def test_load_refuses_a_file_that_is_not_a_json_object(self) -> None:
        self.directory.mkdir(parents=True)
        path = self.directory / "x.json"
        path.write_text("[1, 2]")

        with path.open() as handle, pytest.raises(TypeError, match="does not hold a JSON object"):
            _webhook_spool.load(handle)

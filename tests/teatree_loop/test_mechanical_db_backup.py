"""The mechanical action queues the daily backup for a worker."""

from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import pytest
from django.tasks import TaskResultStatus
from django.test import TestCase, override_settings
from django.utils import timezone
from django_tasks_db.models import DBTaskResult

from teatree.core.models import Loop, LoopState
from teatree.loop.dispatch import dispatch
from teatree.loop.dispatch_tables import MECHANICAL_BY_KIND
from teatree.loop.mechanical import HANDLERS
from teatree.loop.mechanical_db_backup import execute_db_backup, run_db_backup, schedule_db_backup
from teatree.loop.scanners.db_backup import DbBackupScanner
from teatree.loop.tick import TickReport
from teatree.loop.tick_recovery import _execute_mechanical
from teatree.loops.executor_thread import build_executor
from teatree.task_queues import LOOPS_QUEUE, tasks_setting
from teatree.utils.django_db.backup import PostgresTarget, dump_ledger
from tests.teatree_core._migration_graph import core_initial_migration


@override_settings(TASKS=tasks_setting())
class ScheduledDbBackupTestCase(TestCase):
    def _run_queued_backup(self) -> DBTaskResult:
        job = DBTaskResult.objects.ready().get(task_path=execute_db_backup.module_path)
        worker = build_executor(LOOPS_QUEUE, "backup-worker")
        job.claim(worker.worker_id)
        worker.run_task(job)
        return job

    def test_the_tick_queues_the_backup_and_the_worker_writes_it(self) -> None:
        Loop.objects.filter(name="db_backup").update(enabled=True)
        directory = Path(self.enterContext(TemporaryDirectory()))
        report = TickReport(started_at=datetime.now(UTC))
        report.actions.extend(dispatch(DbBackupScanner(backup_dir=directory).scan()))

        _execute_mechanical(report)

        assert report.errors == {}
        assert list(directory.glob("*.dump")) == []
        job = self._run_queued_backup()
        assert job.queue_name == LOOPS_QUEUE
        assert job.status == TaskResultStatus.SUCCESSFUL
        (dump,) = directory.glob("db-*.dump")
        assert ("core", core_initial_migration()) in dump_ledger(dump)

    def test_a_queued_backup_waits_through_a_hold_and_runs_once_when_resumed(self) -> None:
        Loop.objects.filter(name="db_backup").update(enabled=True)
        directory = Path(self.enterContext(TemporaryDirectory()))
        payload = {"backup_dir": str(directory)}
        schedule_db_backup(payload)
        LoopState.objects.pause("db_backup")

        assert self._run_queued_backup().status == TaskResultStatus.SUCCESSFUL
        assert list(directory.glob("db-*.dump")) == []
        retries = DBTaskResult.objects.filter(task_path=execute_db_backup.module_path, status=TaskResultStatus.READY)
        pending = retries.get()
        assert pending.run_after > timezone.now()
        with patch("django.utils.timezone.now", return_value=pending.run_after):
            assert self._run_queued_backup().status == TaskResultStatus.SUCCESSFUL
        assert list(directory.glob("db-*.dump")) == []

        schedule_db_backup(payload)
        pending = retries.get()
        LoopState.objects.resume("db_backup")
        with patch("django.utils.timezone.now", return_value=pending.run_after):
            assert self._run_queued_backup().status == TaskResultStatus.SUCCESSFUL
        assert len(list(directory.glob("db-*.dump"))) == 1
        assert not retries.exists()

    def test_an_unreadable_hold_defers_the_backup_until_the_read_recovers(self) -> None:
        Loop.objects.filter(name="db_backup").update(enabled=True)
        directory = Path(self.enterContext(TemporaryDirectory()))
        schedule_db_backup({"backup_dir": str(directory)})

        with patch.object(type(LoopState.objects), "held_names", side_effect=RuntimeError("hold plane unreadable")):
            assert self._run_queued_backup().status == TaskResultStatus.SUCCESSFUL

        assert list(directory.glob("db-*.dump")) == []
        retries = DBTaskResult.objects.filter(task_path=execute_db_backup.module_path, status=TaskResultStatus.READY)
        pending = retries.get()
        assert pending.run_after > timezone.now()
        with patch("django.utils.timezone.now", return_value=pending.run_after):
            assert self._run_queued_backup().status == TaskResultStatus.SUCCESSFUL
        assert len(list(directory.glob("db-*.dump"))) == 1
        assert not retries.exists()


class TestRunDbBackupHandler:
    def test_registered_in_dispatch_and_handler_tables(self) -> None:
        assert MECHANICAL_BY_KIND["db_backup.due"] == ("mechanical", "run_db_backup")
        assert HANDLERS["run_db_backup"] is schedule_db_backup

    @pytest.mark.usefixtures("django_db_setup")
    def test_writes_a_backup_into_the_payload_dir(self, tmp_path: Path) -> None:
        backups = tmp_path / "backups"

        run_db_backup({"retention_days": 7, "backup_dir": str(backups)})

        [dump] = backups.glob("db-*.dump")
        assert ("core", core_initial_migration()) in dump_ledger(dump)

    @pytest.mark.usefixtures("django_db_setup")
    def test_missing_retention_falls_back_and_still_runs(self, tmp_path: Path) -> None:
        backups = tmp_path / "backups"

        run_db_backup({"backup_dir": str(backups)})

        assert list(backups.glob("db-*.dump"))

    def test_the_worker_receives_an_engine_failure(self) -> None:
        with (
            patch("teatree.utils.django_db.backup.run_backup", side_effect=RuntimeError("boom")),
            pytest.raises(RuntimeError, match="boom"),
        ):
            run_db_backup({"retention_days": 7})

    def test_a_backup_without_a_configured_source_reports_failure(self, tmp_path: Path) -> None:
        with (
            patch.object(PostgresTarget, "of", return_value=PostgresTarget(name="")),
            pytest.raises(RuntimeError, match="no control database is configured to dump"),
        ):
            run_db_backup({"backup_dir": str(tmp_path)})
        assert not list(tmp_path.glob("*.dump"))

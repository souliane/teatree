"""DB-backup scanner: the row decides WHEN, the scanner names WHY."""

from datetime import timedelta
from pathlib import Path

import pytest
from django.utils import timezone

from teatree.loop.scanners.base import ScannerError, ScannerErrorClass
from teatree.loop.scanners.db_backup import DbBackupScanner
from teatree.utils.django_db.backup import DB_BACKUP_RETENTION_DAYS
from tests._backup_artifacts import backup_artifact


class TestDbBackupScanner:
    def test_bootstrap_emits_when_no_backup_exists(self, tmp_path: Path) -> None:
        signals = DbBackupScanner(backup_dir=tmp_path).scan()
        assert len(signals) == 1
        assert signals[0].kind == "db_backup.due"
        assert signals[0].payload["trigger"] == "bootstrap"

    def test_an_existing_backup_reads_as_the_ordinary_cadence_trigger(self, tmp_path: Path) -> None:
        backup_artifact(tmp_path, timezone.now() - timedelta(hours=48))
        signals = DbBackupScanner(backup_dir=tmp_path).scan()
        assert len(signals) == 1
        assert signals[0].payload["trigger"] == "cadence"

    def test_signal_names_the_retention_and_carries_the_backup_dir(self, tmp_path: Path) -> None:
        [signal] = DbBackupScanner(backup_dir=tmp_path).scan()
        assert f"keeping last {DB_BACKUP_RETENTION_DAYS}d" in signal.summary
        assert signal.payload["backup_dir"] == str(tmp_path)

    def test_an_unreadable_dump_does_not_prevent_scheduling_its_replacement(self, tmp_path: Path) -> None:
        dump = backup_artifact(tmp_path, timezone.now() - timedelta(days=1))
        dump.chmod(0)
        try:
            [signal] = DbBackupScanner(backup_dir=tmp_path).scan()
        finally:
            dump.chmod(0o600)
        assert signal.kind == "db_backup.due"
        assert signal.payload["trigger"] == "cadence"

    def test_an_unreadable_backup_dir_raises_instead_of_going_silent(self, tmp_path: Path) -> None:
        """A dir read failure must reach the dispatcher's alarm, not disappear as 'no backup due'.

        Swallowing it into ``[]`` is indistinguishable from a genuinely fresh backup, so the
        directive's own retention guarantee could lapse for good with nothing ever telling the
        owner — the ``ScannerError`` path is what wires this scanner into the existing
        DM-once-per-day escalation every other scanner already gets on a recoverable failure.
        """
        tmp_path.chmod(0)
        try:
            with pytest.raises(ScannerError) as exc_info:
                DbBackupScanner(backup_dir=tmp_path).scan()
        finally:
            tmp_path.chmod(0o700)
        assert exc_info.value.scanner == "db_backup"
        assert exc_info.value.error_class is ScannerErrorClass.UNKNOWN

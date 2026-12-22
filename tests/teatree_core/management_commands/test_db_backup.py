# test-path: cross-cutting — the command and the backup ledger it writes live in different packages
"""``t3 db_backup`` command: dumps the control DB + prunes retention."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from django.core.management import CommandError, call_command

from teatree.utils.django_db.backup import PostgresTarget, dump_ledger
from tests._backup_artifacts import backup_artifact
from tests.teatree_core._migration_graph import core_initial_migration

# ast-grep-ignore: ac-django-no-pytest-django-db
pytestmark = pytest.mark.django_db


class TestDbBackupCommand:
    def test_writes_a_backup_and_reports_it(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        backups = tmp_path / "backups"
        with patch("teatree.utils.django_db.backup.default_backup_dir", return_value=backups):
            call_command("db_backup")

        [dump] = backups.glob("db-*.dump")
        assert ("core", core_initial_migration()) in dump_ledger(dump)
        assert f"backup written: {dump}" in capsys.readouterr().out

    def test_retention_override_prunes_expired_artifacts(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        backups = tmp_path / "backups"
        backups.mkdir()
        expired = backup_artifact(backups, datetime.now(tz=UTC) - timedelta(days=5))
        with patch("teatree.utils.django_db.backup.default_backup_dir", return_value=backups):
            call_command("db_backup", "--retention-days", "1")
        assert not expired.exists()
        assert "pruned 1 backup" in capsys.readouterr().out

    def test_no_database_source_fails_the_requested_backup(self, tmp_path: Path) -> None:
        with (
            patch("teatree.utils.django_db.backup.default_backup_dir", return_value=tmp_path),
            patch.object(PostgresTarget, "of", return_value=PostgresTarget(name="")),
            pytest.raises(CommandError, match="no control database is configured to dump"),
        ):
            call_command("db_backup")
        assert not list(tmp_path.glob("*.dump"))

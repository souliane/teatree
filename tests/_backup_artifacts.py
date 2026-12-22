"""A backup artifact named as the backup engine names it, so its cadence, retention and the doctor's check read it."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

from teatree.utils.django_db.backup import BACKUP_DIR_NAMESPACE, default_backup_dir

# pg_dump --format=custom --no-owner --no-acl --schema-only --schema=public template1
_ARCHIVE = Path(__file__).with_name("fixtures") / "control-schema.dump"


def backup_artifact(directory: Path, at: datetime, *, body: bytes | None = None) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    artifact = directory / f"db-{at.strftime('%Y%m%d-%H%M%S')}.dump"
    artifact.write_bytes(_ARCHIVE.read_bytes() if body is None else body)
    return artifact


def write_backup_artifact(age: timedelta) -> Path:
    """An artifact of the given age in the data directory's backups folder, as the doctor's backup check finds it."""
    return backup_artifact(default_backup_dir(), datetime.now(UTC) - age)


def plant_unreadable_backup_folder(data_dir: Path) -> None:
    (data_dir / BACKUP_DIR_NAMESPACE).touch()

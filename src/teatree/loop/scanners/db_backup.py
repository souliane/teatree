"""Label the daily backup from directory entries. The loop row owns the cadence."""

from dataclasses import dataclass
from pathlib import Path

from teatree.core.models.mode_shape import BACKUP_LOOP
from teatree.loop.scanners.base import ScannerError, ScannerErrorClass, ScanSignal
from teatree.utils.django_db.backup import DB_BACKUP_RETENTION_DAYS, default_backup_dir, existing_backups


@dataclass(slots=True)
class DbBackupScanner:
    """Emit ``db_backup.due`` whenever the loop row ticks it — the row IS the cadence."""

    backup_dir: Path | None = None
    name: str = BACKUP_LOOP

    def scan(self) -> list[ScanSignal]:
        try:
            target_dir = self.backup_dir if self.backup_dir is not None else default_backup_dir()
            trigger = "cadence" if existing_backups(target_dir) else "bootstrap"
        except OSError as exc:
            raise ScannerError(scanner=self.name, error_class=ScannerErrorClass.UNKNOWN, detail=str(exc)) from exc

        return [
            ScanSignal(
                kind="db_backup.due",
                summary=f"control-DB backup due (trigger: {trigger}) — keeping last {DB_BACKUP_RETENTION_DAYS}d",
                payload={"trigger": trigger, "backup_dir": str(target_dir)},
            ),
        ]


__all__ = ["DbBackupScanner"]

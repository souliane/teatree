"""Interpret a backup pass for a caller that requested a new snapshot."""

from pathlib import Path

from teatree.utils.django_db.backup import BackupResult


def required_snapshot(result: BackupResult) -> Path:
    if result.created is None:
        reason = result.skipped_reason or "the backup engine returned no snapshot"
        message = f"No backup written: {reason}. Pruned {len(result.pruned)} expired backup(s)."
        raise RuntimeError(message)
    return result.created

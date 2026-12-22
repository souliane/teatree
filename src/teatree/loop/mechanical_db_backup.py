"""Queue the daily backup for a worker outside the scheduling tick."""

import logging
from datetime import datetime, timedelta
from pathlib import Path

from django.db import transaction
from django.tasks import task
from django.utils import timezone

from teatree.core.admission.dispatch_mask import job_outstanding
from teatree.core.modelkit.advisory_lock import advisory_transaction_lock
from teatree.core.models.mode_shape import BACKUP_LOOP
from teatree.loop.dispatch import ActionPayload
from teatree.loop.loop_state_db import ControlPlanesUnreadableError
from teatree.loops.enable_verdict import loop_admits
from teatree.task_queues import LOOPS_QUEUE
from teatree.utils.django_db import backup
from teatree.utils.django_db.required_backup import required_snapshot

logger = logging.getLogger(__name__)

_HOLD_RETRY_DELAY = timedelta(minutes=5)


def run_db_backup(payload: ActionPayload) -> None:
    backup_dir_raw = payload.get("backup_dir")
    backup_dir = (
        Path(backup_dir_raw) if isinstance(backup_dir_raw, str) and backup_dir_raw else backup.default_backup_dir()
    )
    result = backup.run_backup(backup_dir=backup_dir)
    snapshot = required_snapshot(result)
    logger.info("run_db_backup: wrote %s (pruned %d expired)", snapshot, len(result.pruned))


def _admitted() -> bool:
    try:
        return loop_admits(BACKUP_LOOP)
    except ControlPlanesUnreadableError:
        logger.warning("The backup waits: its hold plane could not be read", exc_info=True)
        return False


@task(queue_name=LOOPS_QUEUE)
def execute_db_backup(backup_dir: str | None) -> None:
    if _admitted():
        run_db_backup({"backup_dir": backup_dir})
    else:
        _enqueue_backup(backup_dir, retry_at=timezone.now() + _HOLD_RETRY_DELAY)


def _enqueue_backup(backup_dir: str | None, *, retry_at: datetime | None = None) -> None:
    task_path = execute_db_backup.module_path
    with transaction.atomic():
        advisory_transaction_lock(task_path)
        if not job_outstanding(task_path, backup_dir, ready_only=retry_at is not None):
            execute_db_backup.using(run_after=retry_at).enqueue(backup_dir)


def schedule_db_backup(payload: ActionPayload) -> None:
    backup_dir = payload.get("backup_dir")
    _enqueue_backup(backup_dir if isinstance(backup_dir, str) else None)


__all__ = ["execute_db_backup", "run_db_backup", "schedule_db_backup"]

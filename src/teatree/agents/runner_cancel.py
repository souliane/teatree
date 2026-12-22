"""Settle a cancelled run's processes before its checkout claim is released."""

import logging
from pathlib import Path

from teatree.core.cleanup.process_table import current_pid_namespace
from teatree.core.models import Task, TaskAttempt
from teatree.core.models.task_cancel_source import CANCEL_SOURCE_KEY, CANCELLED_ROW, cancel_source
from teatree.core.models.task_claim import claim_generation
from teatree.core.worktree.cancel_processes import stop_owned_writers, wait_for_owned_checkout_processes
from teatree.core.worktree.checkout_scope import run_exit_refusal

logger = logging.getLogger(__name__)


def settle_cancelled_checkout(task: Task, checkout: Path) -> None:
    if not Task.objects.filter(CANCELLED_ROW, pk=task.pk).exists():
        return
    if refusal := run_exit_refusal(checkout, ticket_id=task.ticket_id):
        logger.warning("Not settling the processes of cancelled task %s: %s", task.pk, refusal)
        return
    survivors = wait_for_owned_checkout_processes(checkout)
    if not survivors:
        return
    if cancel_source(task) == "owner":
        stop_owned_writers(checkout)
    elif cancel_source(task) == "agent":
        candidates = [
            {"pid": process.pid, "start_ticks": process.started} for process in survivors if process.stoppable
        ]
        namespace = current_pid_namespace()
        if candidates and namespace:
            attempt = (
                TaskAttempt.objects.effective()
                .filter(task=task, result__has_key=CANCEL_SOURCE_KEY)
                .order_by("-pk")
                .first()
            )
            if attempt is not None:
                attempt.result = dict(attempt.result or {}) | {
                    "surviving_writers": {
                        "namespace": namespace,
                        "claim_generation": claim_generation(task),
                        "processes": candidates,
                    }
                }
                attempt.save(update_fields=["result"])

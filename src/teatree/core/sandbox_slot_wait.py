"""A task whose launcher got no sandbox slot waits and is tried again, a bounded number of times."""

import datetime as dt
import logging

from django.db import transaction
from django.utils import timezone

from teatree.core.factory.report import ReportKind, report
from teatree.core.modelkit.task_failure_taxonomy import NO_SANDBOX_SLOT_TEXT
from teatree.core.models import LIMIT_PARKED_PREFIX, Task, TaskAttempt
from teatree.core.models.errors import SeatLostError
from teatree.core.models.task_claim_identity import locked_run_task

logger = logging.getLogger(__name__)

#: How long a task waits after each try whose launcher found no idle sandbox slot; the try after the last wait fails.
NO_SLOT_WAITS_SECONDS = (30, 120, 600, 1800)


@transaction.atomic
def requeue_unseated(task_obj: Task, lost: SeatLostError) -> str:
    """Park *task_obj* for its next wait, or fail it after the last one; returns why it did not run."""
    reason = f"{NO_SANDBOX_SLOT_TEXT} for the launcher ({lost})"
    if locked_run_task(task_obj, allow_unclaimed=True) is None:
        task_obj.complete_with_attempt(exit_code=1, error=reason)
        return reason
    parks = task_obj.attempts.filter(error__contains=NO_SANDBOX_SLOT_TEXT)
    waits = parks.park_observations()
    if waits >= len(NO_SLOT_WAITS_SECONDS):
        reason = f"{reason}; gave up after {waits} waits"
        task_obj.complete_with_attempt(exit_code=1, error=reason)
        report(ReportKind.SANDBOX_SLOT_EXHAUSTED, task_id=task_obj.pk, ticket_id=task_obj.ticket_id, summary=reason)
    else:
        now = timezone.now()
        TaskAttempt.objects.create(  # no-usage: no turn was billed, the launcher never got a sandbox slot
            task=task_obj, ended_at=now, exit_code=1, error=f"{LIMIT_PARKED_PREFIX}{reason}"
        )
        task_obj.park(not_before=now + dt.timedelta(seconds=NO_SLOT_WAITS_SECONDS[waits]))
    logger.info("Task %s got no sandbox slot (%s)", task_obj.pk, reason)
    return reason

"""The resident coordinator runs in every deployment: the worker starts one at start and on its beat if none is active.

One that ended at once is restarted after a wait that doubles with each such end in a row, so a start that keeps
failing never loops and never stops being retried. An admin message starts one without waiting.
"""

import logging
import math
from dataclasses import dataclass
from datetime import datetime, timedelta

from django.db import transaction
from django.utils import timezone

from teatree.core.backend_factory import messaging_from_overlay
from teatree.core.coordinator_turn import resident_coordinators
from teatree.core.models import Task
from teatree.core.models.task_attempt import work_started_at
from teatree.core.models.task_cancel_source import cancel_source
from teatree.core.overlay_loader import get_all_overlays
from teatree.loop.slack_answer.coordinator_route import start_resident_coordinator
from teatree.loop.slack_answer.orchestration import WorkOrigin

logger = logging.getLogger(__name__)

KEEPER_BRIEF = (
    "The factory started its coordinator session; no admin message has arrived yet. Read nothing and run nothing "
    "now: return an `answer` with `no_reply`. Every admin message will reach this session as a new turn."
)
FIRST_RESTART_WAIT = timedelta(minutes=5)
LONGEST_RESTART_WAIT = timedelta(hours=1)
QUICK_RESTARTS_SIGNALLED = 3
#: A quick end older than the one that reaches the longest wait, and than the signal counts, changes nothing.
_QUICK_ENDS_READ = max(QUICK_RESTARTS_SIGNALLED, math.ceil(math.log2(LONGEST_RESTART_WAIT / FIRST_RESTART_WAIT)) + 1)


@dataclass(frozen=True, slots=True)
class QuickEnd:
    task: Task
    ended_at: datetime


def keep_the_coordinator(overlay: str) -> Task | None:
    """Start the overlay's coordinator unless one is active or the wait after a quick end is not over.

    A coordinator the owner stopped stays stopped: their next message starts the next one.
    """
    if (latest := resident_coordinators(overlay).first()) is not None and cancel_source(latest) == "owner":
        return None
    quick = quick_ends(overlay)
    if quick and timezone.now() < quick[0].ended_at + restart_wait(len(quick)):
        return None
    origin = WorkOrigin.coordinator_restart(overlay, text=KEEPER_BRIEF)
    with transaction.atomic():
        task = start_resident_coordinator(origin, said=origin.slack_ts)
        if task is None:
            return None
        task.execution_reason = KEEPER_BRIEF
        task.save(update_fields=["execution_reason"])
    logger.info("Started the coordinator of overlay %s as task %s", overlay, task.pk)
    return task


def restart_wait(quick_ends_in_a_row: int) -> timedelta:
    return min(FIRST_RESTART_WAIT * 2 ** (quick_ends_in_a_row - 1), LONGEST_RESTART_WAIT)


def quick_ends(overlay: str) -> list[QuickEnd]:
    """The overlay's newest ended coordinators that each ended, unstopped, before it worked the first restart wait.

    None while a running one has worked that long. One still starting neither ends the row nor adds to it.
    """
    residents = resident_coordinators(overlay).select_related("ticket")
    now = timezone.now()
    if any(_worked_the_first_wait(work_started_at(task), now) for task in residents.filter(status=Task.Status.CLAIMED)):
        return []
    quick: list[QuickEnd] = []
    for task in residents.exclude(status__in=Task.Status.active())[:_QUICK_ENDS_READ]:
        ended = _quick_end(task)
        if ended is None:
            break
        quick.append(ended)
    return quick


def _worked_the_first_wait(started: datetime | None, until: datetime) -> bool:
    return started is not None and until - started >= FIRST_RESTART_WAIT


def _quick_end(task: Task) -> QuickEnd | None:
    """*task*'s end, when it was not stopped and its latest run did not work the first restart wait.

    One that never ran ended, for the wait, when it was created.
    """
    if cancel_source(task):
        return None
    latest = task.attempts.effective().excluding_parks().with_previous_end().order_by("pk").last()
    if latest is None:
        return QuickEnd(task, task.created_at or timezone.now())
    ended_at = latest.ended_at or latest.started_at
    return None if _worked_the_first_wait(latest.display_started_at, ended_at) else QuickEnd(task, ended_at)


def keep_coordinators() -> list[Task]:
    """One coordinator for each overlay that can reach Slack."""
    return [
        task
        for name in get_all_overlays()
        if messaging_from_overlay(name) is not None and (task := keep_the_coordinator(name)) is not None
    ]

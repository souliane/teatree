"""Coalesce repeated observations of the same effective park."""

from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from django.db import models
from django.db.models.functions import Greatest
from django.utils import timezone

from teatree.core.modelkit.task_failure_taxonomy import classify_failure
from teatree.core.models.task import Task
from teatree.core.models.usage_window_state import ADMISSION_HELD_PREFIX, PARK_ERROR_PREFIXES

if TYPE_CHECKING:
    from teatree.core.models.task_attempt import TaskAttempt


def coalesce_repeated_park(
    model: "type[TaskAttempt]", *, task: object, error: object, ended_at: object
) -> "TaskAttempt | None":
    """The preceding park row this insert repeats verbatim, bumped — or ``None`` to insert."""
    if task is None or not isinstance(error, str) or not error.startswith(PARK_ERROR_PREFIXES):
        return None
    latest = model.objects.effective().filter(task=task).order_by("-started_at", "-pk").first()
    if latest is None or latest.error != error:
        return None
    model.objects.filter(pk=latest.pk).update(
        park_repeats=models.F("park_repeats") + 1,
        failure_kind=classify_failure(error),
        ended_at=Greatest("ended_at", "started_at", ended_at)
        if isinstance(ended_at, datetime)
        else models.F("ended_at"),
    )
    latest.refresh_from_db()
    return latest


#: A waiting task's admission reason is rewritten at most this often, so a refusal repeated every drain is no flood.
ADMISSION_HOLD_EVERY = timedelta(minutes=5)


def record_admission_hold(
    model: "type[TaskAttempt]", task_pk: int, reason: str, *, release_seat: bool, own_park: bool
) -> None:
    """Say why a due PENDING task is not running, where the idle monitor reads, without hiding another park.

    An *own_park* hold is the task's current reason and its first row dates a bounded wait, so it is always written.
    """
    now = timezone.now()
    pending = Task.objects.filter(pk=task_pk, status=Task.Status.PENDING)
    if release_seat:
        pending.update(admitted_at=None)
    effective = model.objects.effective().filter(task_id=task_pk)
    newest = effective.order_by("-pk").values_list("error", "ended_at").first()
    if not own_park and newest is not None and newest[0].startswith(PARK_ERROR_PREFIXES):
        error, ended_at = newest
        if not error.startswith(ADMISSION_HELD_PREFIX) or (ended_at and ended_at > now - ADMISSION_HOLD_EVERY):
            return
    if (task := pending.first()) is not None:
        model.objects.create(  # no-usage: held before any turn was billed
            task=task, ended_at=now, exit_code=1, error=f"{ADMISSION_HELD_PREFIX}{reason.split('; ', 1)[0]}"
        )

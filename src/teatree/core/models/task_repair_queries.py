"""Recorded work iterations and audit observations for a ticket phase."""

from typing import TYPE_CHECKING, cast

from django.apps import apps
from django.db.models import Q
from django.db.models.functions import Coalesce
from django.utils import timezone

from teatree.core.modelkit.phases import normalize_phase, phase_spellings
from teatree.core.modelkit.review_state import review_window_start
from teatree.core.modelkit.task_failure_taxonomy import (
    CANCELLED_PREFIX,
    FAILURE_REPEAT_WINDOW,
    LEASE_EXPIRED_PREFIX,
    PLAN_STALE_PREFIX,
    FailureKind,
    classify_failure,
)
from teatree.core.models.failure_not_work import is_capacity_or_interruption, spent_credential
from teatree.core.models.usage_window_state import LEASE_LOSS_PARK_PREFIX, PARK_ERROR_PREFIXES

if TYPE_CHECKING:
    from datetime import datetime

    from teatree.core.models.task import Task
    from teatree.core.models.task_attempt import TaskAttempt, TaskAttemptQuerySet
    from teatree.core.models.ticket import Ticket


_AUDIT_PREFIXES = (CANCELLED_PREFIX, PLAN_STALE_PREFIX, LEASE_EXPIRED_PREFIX)


def _attempt_model() -> "type[TaskAttempt]":
    return cast("type[TaskAttempt]", apps.get_model("core", "TaskAttempt"))


def repair_observations(attempts: "TaskAttemptQuerySet") -> list["TaskAttempt"]:
    ordered = attempts.effective().excluding_parks().order_by("pk")
    return [attempt for attempt in ordered if not is_capacity_or_interruption(attempt.error)]


def _is_repair_work(error: str) -> bool:
    return (
        not error.startswith(PARK_ERROR_PREFIXES + _AUDIT_PREFIXES)
        and classify_failure(error) != FailureKind.HEAD_SUPERSEDED
        and not is_capacity_or_interruption(error)
    )


def repair_iterations(attempts: "TaskAttemptQuerySet") -> list["TaskAttempt"]:
    """Executed work attempts in a queryset, oldest first."""
    sources = attempts.effective().excluding_parks()
    work = [attempt for attempt in sources.order_by("pk") if _is_repair_work(attempt.error)]
    successor_errors = (
        _attempt_model()
        .objects.effective()
        .filter(fallback_from_attempt__in=sources)
        .values_list("fallback_from_attempt_id", "error")
    )
    superseded_ids = {source_id for source_id, error in successor_errors if _is_repair_work(error)}
    return [attempt for attempt in work if attempt.pk not in superseded_ids]


def in_review_window(attempts: "TaskAttemptQuerySet", ticket: "Ticket", phase: str) -> "TaskAttemptQuerySet":
    """A reviewer ticket's review attempts count from its latest re-arm, so an older head's spend never halts it."""
    if normalize_phase(phase) != "reviewing" or ticket.role != "reviewer":
        return attempts
    return attempts.filter(pk__gt=review_window_start(ticket.extra) or 0)


def _ticket_phase_attempts(ticket_id: int, phase: str) -> "TaskAttemptQuerySet":
    attempts = _attempt_model().objects.filter(
        task__ticket_id=ticket_id,
        task__phase__in=phase_spellings(normalize_phase(phase)),
    )
    if normalize_phase(phase) != "reviewing":
        return attempts
    ticket = cast(
        "Ticket | None", apps.get_model("core", "Ticket").objects.only("role", "extra").filter(pk=ticket_id).first()
    )
    return attempts if ticket is None else in_review_window(attempts, ticket, phase)


def ticket_phase_iterations(ticket_id: int, phase: str, *, since: "datetime | None" = None) -> list["TaskAttempt"]:
    """Work attempts for a ticket and normalized phase, across re-queued task rows."""
    attempts = _ticket_phase_attempts(ticket_id, phase)
    return repair_iterations(attempts if since is None else attempts.filter(started_at__gt=since))


def ticket_phase_observations(ticket_id: int, phase: str) -> list["TaskAttempt"]:
    """Every non-capacity attempt for a ticket and normalized phase, audit rows included."""
    return repair_observations(_ticket_phase_attempts(ticket_id, phase))


def phase_attempts(task: "Task") -> list["TaskAttempt"]:
    """Work attempts for the task's ticket and phase."""
    return ticket_phase_iterations(task.ticket_id, task.phase)


def inside_repeat_window(
    attempts: "TaskAttemptQuerySet", *, through: "TaskAttempt | None" = None
) -> "TaskAttemptQuerySet":
    """Recent terminal failures, ordered by finish time. A callback sees evidence observed through its own attempt."""
    now = timezone.now()
    # Older terminal records can lack an outcome. A zero exit with an error was a refusal.
    legacy = Q(outcome="", exit_code__isnull=False) & ~Q(exit_code=0, error="")
    finished = (
        attempts.effective()
        .filter(Q(outcome__in=_attempt_model().FAILED_OUTCOMES) | legacy)
        .alias(finished=Coalesce("ended_at", "started_at"))
        .filter(finished__range=(now - FAILURE_REPEAT_WINDOW, now))
    )
    if through is not None:
        # Earlier installations recorded only the attempt timestamps.
        observed = through.outcome_recorded_at or through.ended_at or through.started_at
        finished = finished.alias(observed=Coalesce("outcome_recorded_at", "finished")).filter(
            Q(observed__lt=observed) | Q(observed=observed, pk__lte=through.pk)
        )
    return finished.order_by("finished", "pk")


def attempts_of_kind(task: "Task", kind: str, *, through: "TaskAttempt | None" = None) -> list["TaskAttempt"]:
    """Non-park attempts of the task's ticket and phase that failed as *kind* inside the window, oldest first.

    The one count of a repeated failure: the requeue sweep halts on it and the repeat-failure triage opens on it.
    Counted across task rows, so a new task for the same phase starts from what the phase already spent; the
    kind is re-derived, so an older row counts. A success is no failure, whatever its blank error classifies as.
    """
    phase_attempts = _ticket_phase_attempts(task.ticket_id, task.phase).excluding_parks()
    return [
        attempt
        for attempt in inside_repeat_window(phase_attempts, through=through)
        if classify_failure(attempt.error) == kind and not spent_credential(attempt.error)
    ]


def lease_loss_parks(task: "Task") -> int:
    """How often the task's runs parked on a lost lease inside the repeat window."""
    since = timezone.now() - FAILURE_REPEAT_WINDOW
    return task.attempts.filter(error__startswith=LEASE_LOSS_PARK_PREFIX, ended_at__gte=since).park_observations()


def next_repair_iteration(attempt: "TaskAttempt") -> int:
    """Stamp a pending attempt against the rows the repair budget will count."""
    if not _is_repair_work(attempt.error):
        return 0
    prior = phase_attempts(attempt.task)
    source_id = cast("int | None", attempt.__dict__["fallback_from_attempt_id"])
    return 1 + sum(row.pk != source_id for row in prior)

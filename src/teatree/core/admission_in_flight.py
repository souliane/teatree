"""A follow-up of work already running takes the seat its finished parent freed, ahead of the ranked walk.

A run whose latest attempt parked for a deploy takes its seat ahead of ordinary follow-ups.
A loop-lane row (a colleague's review, a periodic phase) never does: it seats through the loop lane.

Only the hard holds stop it: the guard brakes, a recorded peril, a measured capacity line at or
under its danger line, one live seat per ticket, a run of consecutive immediate hops, and the
live-seat cap. The keep-seat window and the hop limit do not apply to a ticket that has started.
New work keeps queueing by rank against the measured bound.
"""

import logging
from collections.abc import Callable
from datetime import datetime, timedelta

from django.db import transaction
from django.db.models import Exists, OuterRef, Q, QuerySet, Subquery
from django.utils import timezone

from teatree.core.admission.measured_admission import capacity_danger, seat_ceiling
from teatree.core.admission.measured_runtime import capacity_inputs, recorded_count, recorded_peril
from teatree.core.admission_priority import ADMISSION_ORDER, admission_priority_annotations, started_ticket_q
from teatree.core.agent_admission import AgentAdmission, headless_capacity
from teatree.core.factory.task_retirement import retire_if_irrelevant
from teatree.core.factory.yield_gate import start_brake_denial
from teatree.core.managers_admission import RunPlaces, SeatedApart, _lane_occupancy_q, _lane_under_ceiling
from teatree.core.managers_task_claim import TaskClaim
from teatree.core.models import Task, TaskAttempt
from teatree.core.models.usage_window_state import DEPLOY_CHECKPOINT_PARK_PREFIX

logger = logging.getLogger(__name__)

KEEP_SEAT_WINDOW = timedelta(minutes=30)
MAX_IMMEDIATE_HOPS = 6


def live_seat_cap() -> int:
    """Readers use the worker's published decision, bounded by the same emergency stop."""
    slots = capacity_inputs()
    return recorded_count() if slots is None else seat_ceiling(slots)


def immediate_hops(task: Task) -> int:
    """This start plus the unbroken run of ancestors that started within the keep-seat window of their creation."""
    hops, ancestor = 1, task.parent_task
    while (
        ancestor is not None
        and hops <= MAX_IMMEDIATE_HOPS
        and ancestor.status == Task.Status.COMPLETED
        and ancestor.admitted_at is not None
        and ancestor.admitted_at - ancestor.created_at <= KEEP_SEAT_WINDOW
    ):
        hops += 1
        ancestor = ancestor.parent_task
    return hops


def _last_deploy_park() -> QuerySet[TaskAttempt]:
    last_attempt = TaskAttempt.objects.effective().filter(task_id=OuterRef("task_id")).order_by("-pk").values("pk")[:1]
    return TaskAttempt.objects.effective().filter(
        task_id=OuterRef("pk"), pk=Subquery(last_attempt), error__startswith=DEPLOY_CHECKPOINT_PARK_PREFIX
    )


def _continuation_q(now: datetime) -> Q:
    parent_just_ended = TaskAttempt.objects.effective().filter(
        task_id=OuterRef("parent_task_id"), ended_at__gte=now - KEEP_SEAT_WINDOW
    )
    deploy_parked = _last_deploy_park()
    deploy_just_parked = deploy_parked.filter(ended_at__gte=now - KEEP_SEAT_WINDOW)
    ticket_seated_elsewhere = Task.objects.filter(_lane_occupancy_q(now, lane=None), ticket_id=OuterRef("ticket_id"))
    parent_done = Q(parent_task__status=Task.Status.COMPLETED)
    within_the_window = (parent_done & Exists(parent_just_ended)) | Exists(deploy_just_parked)
    started_any_time = started_ticket_q() & (parent_done | Exists(deploy_parked))
    return (
        (within_the_window | started_any_time)
        & ~Exists(ticket_seated_elsewhere.exclude(pk=OuterRef("pk")))
        & SeatedApart.shared_rows()
    )


def _refusal(task: Task, admission: AgentAdmission) -> str | None:
    if not task.ticket.has_dispatchable_overlay():
        return f"unknown overlay {task.ticket.overlay!r}"
    if denied := start_brake_denial(task):
        return denied
    started = Task.objects.filter(started_ticket_q(), pk=task.pk).exists()
    if not started and (hops := immediate_hops(task)) > MAX_IMMEDIATE_HOPS:
        return f"{hops} consecutive immediate starts on ticket {task.ticket_id}; it rejoins the ranked queue"
    return admission.pool_verdict(task).claim_denied_reason(task.phase, seated=True)


@transaction.atomic
def _book(task: Task, now: datetime, cap: int, places: RunPlaces | None) -> bool:
    """Seat a follow-up under the live-seat cap shared across pod sizes."""
    peril, measured = RunPlaces.booking_measures()
    if peril:
        return False
    seat = Task.objects.waiting_for_admission().filter(_continuation_q(now))
    if places is not None and places.total is None:
        pool = places.admission_pool(min(cap, measured))
        seat = seat.filter(pool.room(now, task.pk))
    else:
        seat = seat.filter(_lane_under_ceiling(now, cap, lane=None))
    return TaskClaim.book(seat, task.pk, now)


def seat_continuations(admission: AgentAdmission, *, at: str, dispatch: Callable[[int, str], bool]) -> list[int]:
    now = timezone.now()
    candidates = list(
        Task.objects.waiting_for_admission()
        .filter(_continuation_q(now))
        .annotate(**admission_priority_annotations())
        .order_by(Exists(_last_deploy_park()).desc(), *ADMISSION_ORDER)
    )
    if not candidates:
        return []
    if (danger := recorded_peril() or capacity_danger(headless_capacity().inputs)) is not None:
        logger.warning("Holding %s in-flight follow-up(s) at %s: %s", len(candidates), at, danger)
        return []
    cap = live_seat_cap()
    seated: list[int] = []
    for task in candidates:
        # A superseded follow-up would hold its ticket's one seat while its claim is refused, for the whole window.
        if retire_if_irrelevant(task, at=f"in-flight seat ({at})"):
            continue
        if (refused := _refusal(task, admission)) is not None:
            logger.info("Follow-up task %s queues by rank at %s: %s", task.pk, at, refused)
        elif not _book(task, now, cap, admission.places):
            logger.info("Follow-up task %s queues by rank at %s: live-seat cap %s or run pool full", task.pk, at, cap)
        elif dispatch(task.pk, task.phase):
            seated.append(task.pk)
            logger.info("Follow-up task %s (phase=%s) took its parent's seat at %s", task.pk, task.phase, at)
    return seated

"""Phase-aware queue routing and the one admission walk for headless task execution."""

import logging

from django.utils import timezone

from teatree.core import agent_admission
from teatree.core.admission.dispatch_mask import (
    headless_admission_block_reason,
    job_outstanding,
    task_admission_block_reason,
)
from teatree.core.admission.hold import AdmissionHold, claim_block_hold
from teatree.core.admission_in_flight import seat_continuations
from teatree.core.admission_priority import ADMISSION_ORDER, admission_priority_annotations
from teatree.core.factory.task_retirement import retire_if_irrelevant
from teatree.core.factory.yield_gate import start_brake_denial
from teatree.core.managers_admission import LoopPlace, _held_checkout_rows, in_loop_lane
from teatree.core.modelkit.phases import COORDINATING_PHASE, PhaseCost, is_coordinating, phase_cost
from teatree.core.models import Task, TaskAttempt
from teatree.core.tasks import drain_queue, execute_task
from teatree.task_queues import (
    CHEAP_TASK_QUEUE,
    COORDINATOR_TASK_QUEUE,
    DEFAULT_TASK_QUEUE,
    LOOP_LANE_TASK_QUEUE,
    LOOPS_QUEUE,
    PERIODIC_TASK_QUEUE,
)
from teatree.utils.throttled_log import digitless, info_throttled

logger = logging.getLogger(__name__)

#: Bound from the real task, so a test's patched ``execute_task`` stand-in still reads real queue rows.
EXECUTE_TASK_PATH = execute_task.module_path


def pending_admission_reason(phase: str) -> str | None:
    return headless_admission_block_reason(
        owner_message=is_coordinating(phase)
    ) or agent_admission.agent_admission_verdict().denied_reason(phase)


def owner_message_hold() -> AdmissionHold | None:
    """Where the hold on the owner's own message comes from, or ``None`` when no guard holds it."""
    if headless_admission_block_reason(owner_message=True):
        return claim_block_hold() or AdmissionHold.PAUSED
    return agent_admission.agent_admission_verdict().coordinating_guard_hold


def owner_message_in_flight() -> bool:
    """Whether a coordinating task holds its seat: running, or admitted and about to run."""
    return Task.objects.filter(phase=COORDINATING_PHASE).lane_occupancy(PhaseCost.ANSWERING) > 0


def enqueue_execution(task_id: int, phase: str) -> bool:
    """Route reserved and cheap phases to their executors; a task keeps at most one waiting or running job."""
    if job_outstanding(EXECUTE_TASK_PATH, task_id):
        logger.info("execute_task already outstanding for task %s; not queuing another", task_id)
        return False
    if is_coordinating(phase):
        queue_name = COORDINATOR_TASK_QUEUE
    elif LoopPlace.kind_of(phase, task_id) is not None:
        queue_name = PERIODIC_TASK_QUEUE
    elif in_loop_lane(phase, task_id):
        queue_name = LOOP_LANE_TASK_QUEUE
    elif phase_cost(phase) is not PhaseCost.EXPENSIVE:
        queue_name = CHEAP_TASK_QUEUE
    else:
        queue_name = DEFAULT_TASK_QUEUE
    execute_task.using(queue_name=queue_name).enqueue(task_id, phase)
    return True


def queue_walk_when_due(task: Task) -> None:
    """Queue one walk for a parked task's due time: with nothing saving, only the five-minute drain would take it."""
    drain_queue.using(queue_name=LOOPS_QUEUE, run_after=task.not_before).enqueue()


def admit_waiting_tasks(*, at: str) -> list[int]:
    """Seat and enqueue waiting rows in admission order; return the enqueued pks.

    The post_save receiver and the queue drain both run this walk, so a newly saved row
    can never be admitted ahead of an older row waiting in the same lane. A row the relevance
    rule rejects is retired instead of seated.
    """
    held = {coordinating: headless_admission_block_reason(owner_message=coordinating) for coordinating in (False, True)}
    if held[False]:
        if held[True] and headless_admission_block_reason(own_pool=True):
            info_throttled(
                logger,
                f"admission-withheld:{digitless(held[True])}",
                "Withholding headless admission at %s: %s",
                at,
                held[True],
            )
            return []
        info_throttled(
            logger,
            f"admission-owner-only:{digitless(held[False])}",
            "Admitting only the owner's messages at %s: %s",
            at,
            held[False],
        )
    admission = agent_admission.agent_admission_verdict()
    if not held[False]:
        admission = admission.reconciled()
    admission.log_denials()
    waiting = (
        Task.objects.waiting_for_admission().annotate(**admission_priority_annotations()).order_by(*ADMISSION_ORDER)
    )
    enqueued = [] if held[False] else seat_continuations(admission, at=at, dispatch=enqueue_execution)
    for task_pk, holder in _held_checkout_rows(Task.objects.all(), timezone.now()).values_list("pk", "held_by"):
        TaskAttempt.objects.record_admission_hold(task_pk, f"its ticket's checkout is held by {holder}")
    for task in waiting:
        coordinating = is_coordinating(task.phase)
        if held[coordinating] and task_admission_block_reason(task.pk, owner_message=coordinating):
            continue
        if retire_if_irrelevant(task, at=f"admission ({at})"):
            continue
        if (
            task.ticket.has_dispatchable_overlay()
            and not start_brake_denial(task)
            and not job_outstanding(EXECUTE_TASK_PATH, task.pk)
            and admission.pool_verdict(task).admit(task.pk, task.phase, at=at)
            and enqueue_execution(task.pk, task.phase)
        ):
            logger.info("Enqueued task %s (phase=%s) at %s", task.pk, task.phase, at)
            enqueued.append(task.pk)
    return enqueued

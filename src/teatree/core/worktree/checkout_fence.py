"""Refuse a writing task while another claim holds a checkout it may write, and capture what its checkouts hold."""

import logging
from datetime import timedelta
from pathlib import Path

from django.db import transaction
from django.utils import timezone

from teatree.core.cleanup.unshipped_work import capture_unshipped_work
from teatree.core.factory.stuck_ticket_halt import REPEATED_PARK_THRESHOLD, record_ticket_halt
from teatree.core.modelkit.phase_tools import phase_writes_checkout
from teatree.core.modelkit.phases import phase_cost
from teatree.core.models import Task, TaskAttempt
from teatree.core.models.checkout_exit import mark_verified_checkout_run
from teatree.core.models.task_checkout import task_checkout_path, task_checkout_rows, task_part
from teatree.core.models.task_claim_identity import locked_run_task
from teatree.core.models.usage_window_state import CHECKOUT_PARKED_PREFIX
from teatree.core.models.worktree_occupancy import (
    OccupancyHolder,
    WorktreeOccupiedError,
    _worktree_at,
    acquire,
    checkout_capacity_opened,
    drop_refused_tenure,
    occupancy_holder,
    release,
    task_holder_id,
)
from teatree.core.worktree.checkout_attest import checkout_rows
from teatree.core.worktree.occupancy import release_if_holder_gone
from teatree.core.worktree.ticket_branch import return_to_ticket_branch

logger = logging.getLogger(__name__)

_PARK_RETRY = timedelta(minutes=30)


class CheckoutFenceError(RuntimeError):
    pass


class CheckoutHeldElsewhereError(WorktreeOccupiedError, CheckoutFenceError):
    """A refusal that names the holder, so the parked attempt wakes when that claim is released."""


def writes_checkout(task: Task) -> bool:
    return phase_writes_checkout(task.phase)


def _refuse_if_held_elsewhere(task: Task, path: str) -> None:
    mine = (task_holder_id(task), task.claimed_by_session)
    rows = {row.pk: row for row in task_checkout_rows(task)}
    for row in list(rows.values()):
        if row.worktree_path:
            rows.update({other.pk: other for other in checkout_rows(row.worktree_path)})
    for row in rows.values():
        release_if_holder_gone(row)
        holder = occupancy_holder(row)
        if holder is None or (holder.holder, holder.holder_session) == mine:
            continue
        held = _worktree_at(task.ticket, path)
        if held is not None:
            drop_refused_tenure(held, holder=mine[0], holder_session=mine[1])
        message = f"checkout {row.worktree_path} is held by {holder.describe()}"
        if row.ticket_id != task.ticket.pk:
            raise CheckoutFenceError(message)
        raise CheckoutHeldElsewhereError(message, holder=holder)


def _capture_unshipped_work(task: Task, path: str) -> None:
    try:
        for row in task_checkout_rows(task):
            if row.worktree_path:
                capture_unshipped_work(Path(row.worktree_path), branch=row.branch, overlay=row.overlay)
    except Exception:
        logger.exception("checkout %s: unshipped work could not be captured; the run goes ahead", path)


def verify_task_checkout(task: Task, path: str) -> None:
    if not path:
        return
    return_to_ticket_branch(task, path)
    if not writes_checkout(task):
        return
    _refuse_if_held_elsewhere(task, path)
    _capture_unshipped_work(task, path)
    mark_verified_checkout_run()


@transaction.atomic
def park_task_checkout(
    task: Task,
    *,
    reason: str,
    behind: OccupancyHolder | None = None,
    unknown_holder: bool = False,
) -> TaskAttempt:
    late = locked_run_task(task, allow_unclaimed=True) is None
    prior = TaskAttempt.objects.effective().filter(task__ticket=task.ticket).order_by("-pk").first()
    previous = prior.result if prior is not None and isinstance(prior.result, dict) else {}
    episode = (
        previous.get("checkout_episode")
        if str(previous.get("summary", "")).startswith(CHECKOUT_PARKED_PREFIX)
        else None
    )
    blocker = {"occupied_by": {"holder": behind.holder, "session": behind.holder_session}} if behind is not None else {}
    attempt = TaskAttempt.objects.create(  # no-usage: checkout refused before a harness turn was billed
        task=task,
        ended_at=timezone.now(),
        exit_code=0,
        error=f"{CHECKOUT_PARKED_PREFIX}{reason}",
        late_interruption=late,
        result={
            "summary": f"{CHECKOUT_PARKED_PREFIX}{reason}",
            "checkout_episode": episode or f"attempt:{task.pk}",
            **blocker,
        },
    )
    if late:
        return attempt
    result = {**attempt.result, **blocker}
    if behind is None:
        result.pop("occupied_by", None)
    if episode is None:
        result["checkout_episode"] = f"attempt:{attempt.pk}"
    if result != attempt.result:
        TaskAttempt.objects.filter(pk=attempt.pk).update(result=result)
        attempt.result = result
    own_row = Task.objects.filter(pk=task.pk)
    seat_freed = bool(own_row.lane_occupancy(phase_cost(task.phase)))
    holders = (occupancy_holder(row) for row in task_checkout_rows(task).exclude(occupied_by=""))
    own_row.update(admitted_at=None)
    task.admitted_at = None
    repeats = attempt.park_observations
    task.park(not_before=min([timezone.now() + _PARK_RETRY, *(held.expires_at for held in holders if held)]))
    rearmed = _rearm_if_occupancy_cleared(task, behind=behind, unknown_holder=unknown_holder)
    halt_reason = f"checkout parked: {reason}"
    stamp = (task.ticket.extra or {}).get("stuck_halt")
    if (
        isinstance(stamp, dict)
        and str(stamp.get("reason", "")).startswith("checkout parked: ")
        and (rearmed or stamp.get("reason") != halt_reason)
    ):
        task.ticket.merge_extra(pop_keys=["stuck_halt"])
    if repeats >= REPEATED_PARK_THRESHOLD and behind is None and not rearmed:
        record_ticket_halt(task.ticket, reason=halt_reason)
    if seat_freed or rearmed:
        checkout_capacity_opened.send(sender=Task)
    if rearmed:
        return attempt
    return attempt


def _still_held_by(task: Task, behind: OccupancyHolder) -> bool:
    return (
        task_checkout_rows(task)
        .filter(
            occupied_by=behind.holder,
            occupied_by_session=behind.holder_session,
            occupancy_expires_at__gt=timezone.now(),
        )
        .exists()
    )


def _rearm_if_occupancy_cleared(task: Task, *, behind: OccupancyHolder | None, unknown_holder: bool) -> int:
    if behind is not None:
        if _still_held_by(task, behind):
            return 0
        return Task.objects.filter(pk=task.pk).rearm_parked_behind(
            holder=behind.holder, holder_session=behind.holder_session
        )
    if not unknown_holder or any(
        occupancy_holder(row) is not None for row in task_checkout_rows(task).exclude(occupied_by="")
    ):
        return 0
    now = timezone.now()
    return Task.objects.filter(pk=task.pk, status=Task.Status.PENDING, not_before__gt=now).update(
        not_before=now, admitted_at=None
    )


def park_refused_checkout(task: Task, refusal: WorktreeOccupiedError | CheckoutFenceError) -> TaskAttempt:
    behind = refusal.holder if isinstance(refusal, WorktreeOccupiedError) else None
    unknown_holder = isinstance(refusal, WorktreeOccupiedError) and behind is None
    return park_task_checkout(task, reason=str(refusal), behind=behind, unknown_holder=unknown_holder)


def claim_task_checkout_or_park(task: Task, *, lease_seconds: int | None = None) -> TaskAttempt | None:
    """Hold the claim's checkout for every phase, as the worker does, and fence a writing one."""
    path = task_checkout_path(task)
    if not path:
        part = task_part(task.pk)
        return None if part is None else park_task_checkout(task, reason=f"the checkout of part {part.name} is gone")
    worktree = _worktree_at(task.ticket, path)
    if worktree is None:
        return park_task_checkout(task, reason=f"checkout {path} has no Worktree row")
    holder = task_holder_id(task)
    session = task.claimed_by_session
    release_if_holder_gone(worktree)
    try:
        acquire(worktree, holder=holder, holder_session=session, lease_seconds=lease_seconds)
    except WorktreeOccupiedError as exc:
        return park_refused_checkout(task, exc)
    try:
        verify_task_checkout(task, path)
    except CheckoutFenceError as exc:
        release(worktree, holder=holder, holder_session=session)
        return park_refused_checkout(task, exc)
    return None

"""The yield signal and the per-task start brakes: a collapsed yield stops every phase but an owner's Slack answer."""

import datetime as dt
from typing import TYPE_CHECKING, cast

from django.apps import apps
from django.db.models import Count, Exists, OuterRef, Q
from django.utils import timezone

from teatree.core.admission_governor import YieldSignal
from teatree.core.backend_factory import messaging_from_overlay
from teatree.core.factory.ci_queue_hold import ci_queue_denial
from teatree.core.modelkit.phases import PhaseCost, phase_cost
from teatree.core.modelkit.task_status import TaskStatus
from teatree.loop.owner_identity import asker_level
from teatree.types import AskerLevel
from teatree.utils.url_slug import is_slack_conversation_anchor

if TYPE_CHECKING:
    from teatree.core.managers_task_claim import ClaimCandidate
    from teatree.core.models import Task, TaskAttempt
    from teatree.core.models.thread_binding import SessionCommand

#: Terminal tasks inside this window feed the yield-per-token signal.
YIELD_WINDOW = dt.timedelta(hours=6)


def read_yield_signal(now: dt.datetime | None = None) -> YieldSignal:
    """Terminal task outcomes in the recent window — high burn producing nothing.

    Windowed on ``created_at``: ``Task`` carries no completion timestamp, and a task
    created inside the window has necessarily spent its tokens inside it, which is the
    quantity the yield ratio is about.
    """
    task_model = cast("type[Task]", apps.get_model("core", "Task"))
    attempts = cast("type[TaskAttempt]", apps.get_model("core", "TaskAttempt")).objects.filter(task=OuterRef("pk"))
    spent_tokens = Exists(attempts.filter(Q(input_tokens__gt=0) | Q(output_tokens__gt=0)))
    recent = task_model.objects.filter(created_at__gte=(now or timezone.now()) - YIELD_WINDOW)
    counts = recent.aggregate(
        completed=Count("pk", filter=Q(status=task_model.Status.COMPLETED)),
        failed=Count("pk", filter=Q(Q(status=task_model.Status.FAILED), spent_tokens)),
    )
    return YieldSignal(completed=counts["completed"], failed=counts["failed"])


def _is_owner_answer(task: "ClaimCandidate") -> bool:
    """Whether *task* answers an admin in Slack, never a forge commenter.

    Only the Slack dispatch mints a conversation anchor or a ``SessionCommand``, and only after the
    inbound recorder admitted the sender; a first-contact lane also names that sender in
    ``requested_by``, whose level is read by ``asker_level``.
    """
    if phase_cost(task.phase) is not PhaseCost.ANSWERING:
        return False
    if cast("type[SessionCommand]", apps.get_model("core", "SessionCommand")).objects.filter(task=task).exists():
        return True
    ticket = task.ticket
    if not is_slack_conversation_anchor(ticket.issue_url):
        return False
    platform, _, slack_id = ticket.requested_by.partition(":")
    backend = messaging_from_overlay(ticket.overlay or None)
    return platform == "slack" and asker_level(slack_id, backend) is AskerLevel.ADMIN


def yield_collapse_denial(task: "ClaimCandidate", *, claiming: bool = False) -> str | None:
    """Why *task* may not start while the yield is collapsed; an owner's Slack answer is never refused."""
    if (not claiming and task.status != TaskStatus.PENDING) or _is_owner_answer(task):
        return None
    signal = read_yield_signal()
    if not signal.collapsed:
        return None
    return f"yield collapsed ({signal.completed}/{signal.samples} terminal tasks completed)"


def start_brake_denial(task: "ClaimCandidate", *, claiming: bool = False) -> str | None:
    """Why *task* may not start while work does not land: a collapsed yield, or a busy CI queue for a push."""
    return yield_collapse_denial(task, claiming=claiming) or ci_queue_denial(task, claiming=claiming)


__all__ = ["YIELD_WINDOW", "read_yield_signal", "start_brake_denial", "yield_collapse_denial"]

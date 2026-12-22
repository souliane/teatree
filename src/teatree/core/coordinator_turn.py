"""The factory's one coordinator: which task is it, whether it runs, and whether another coordinating task waits for it.

Every admin coordinating task is the resident coordinator: the single admin seat makes them run one at a time, and each
continues the conversation of the one before it. A colleague's coordinating run is a separate, bounded read-only run.
"""

from typing import TYPE_CHECKING

from django.db.models import Q, QuerySet
from django.dispatch import Signal
from django.utils import timezone

from teatree.core.managers_admission import SeatedApart, _admin_asked_q, _unseated_q
from teatree.core.managers_task_claim import _claimable_now_q
from teatree.core.modelkit.phases import is_coordinating
from teatree.core.models import Task
from teatree.core.models.asker import asker_is_admin

if TYPE_CHECKING:
    from teatree.core.managers_task_claim import ClaimCandidate

coordinating_turn_ended = Signal()


def is_resident_coordinator(task: "ClaimCandidate") -> bool:
    return is_coordinating(task.phase) and asker_is_admin(task.slack_answer_context())


def every_resident_coordinator() -> QuerySet[Task]:
    return Task.objects.filter(_admin_asked_q(), SeatedApart.coordinating())


def resident_coordinators(overlay: str) -> QuerySet[Task]:
    """The overlay's admin coordinating tasks, newest first: the active ones are the resident session and its next."""
    return every_resident_coordinator().filter(ticket__overlay=overlay).order_by("-pk")


def resident_coordinator_active(overlay: str) -> bool:
    return resident_coordinators(overlay).filter(status__in=Task.Status.active()).exists()


def another_coordinator_waits(behind: Task) -> bool:
    """Whether a due coordinating row of *behind*'s asker class, other than *behind*, waits for its seat."""
    now = timezone.now()
    waiting = Task.objects.filter(
        _claimable_now_q(now),
        _unseated_q(now),
        SeatedApart.coordinating(),
        status=Task.Status.PENDING,
    ).exclude(pk=behind.pk)
    admins = Q(pk__in=waiting.filter(_admin_asked_q()).values("pk"))
    return waiting.filter(admins if is_resident_coordinator(behind) else ~admins).exists()

"""Failed newest tasks whose tickets either need a successor or are explicitly parked."""

from collections.abc import Callable
from datetime import datetime, timedelta

from django.db import transaction
from django.db.models import Exists, OuterRef, Q, QuerySet, Subquery
from django.utils import timezone

from teatree.config.phase_names import REVIEW_PHASES
from teatree.core.forge_url import is_synthetic_ticket_url
from teatree.core.modelkit.gate_registry import UNPARK_TICKET, get_resolver
from teatree.core.modelkit.review_state import review_discharged_at, reviewed_head
from teatree.core.modelkit.task_failure_taxonomy import HALT_STAMP, VENUE_LIMITED, FailureKind
from teatree.core.models import PullRequest, Task, TaskAttempt, Ticket
from teatree.core.models.blocked_step import RECOVERY_MARKER_PREFIX, set_aside_cards
from teatree.core.models.merge_clear import is_commit_sha
from teatree.core.models.review_target import review_target_for_task
from teatree.core.models.task_repair_queries import in_review_window
from teatree.core.models.ticket_external_review import live_failed_tasks, read_review_pr_state, schedule_external_review
from teatree.core.models.ticket_review_admission import preread_admission_facts

AGED_PARK = timedelta(days=14)
_PARKED = Q(execution_reason__contains=HALT_STAMP) | Q(failure_kind=FailureKind.CANCELLED)

TaskPair = tuple[int, int]
_INVESTIGATE = "Investigate why the previous review stopped, then finish the review with a changed approach."


def _failed_newest_tasks() -> QuerySet[Task]:
    latest = Task.objects.filter(ticket_id=OuterRef("ticket_id")).order_by("-pk").values("pk")[:1]
    active = Task.objects.filter(ticket_id=OuterRef("ticket_id"), status__in=Task.Status.active())
    return (
        Task.objects.filter(status=Task.Status.FAILED, pk=Subquery(latest))
        .exclude(Exists(active))
        .select_related("ticket")
        .order_by("pk")
    )


def _aged_parked_queryset(now: datetime | None = None) -> QuerySet[Task]:
    open_pull_request = PullRequest.objects.live().filter(ticket_id=OuterRef("ticket_id"))
    return (
        _failed_newest_tasks()
        .filter(_PARKED, created_at__lt=(now or timezone.now()) - AGED_PARK)
        .exclude(ticket__state=Ticket.State.REVIEW_REQUESTED)
        .exclude(Exists(open_pull_request))
    )


def _deliverable(tasks: QuerySet[Task]) -> list[Task]:
    live = live_failed_tasks(tasks, settled=Ticket.inactive_states() | {Ticket.State.PR_OPENED})
    return [task for task in live if not is_synthetic_ticket_url(task.ticket.issue_url)]


def parked_failed_tasks() -> list[Task]:
    return _deliverable(_failed_newest_tasks().filter(_PARKED))


def silent_freeze_tasks() -> list[Task]:
    return _deliverable(_failed_newest_tasks().exclude(_PARKED))


def aged_parked_tasks(now: datetime | None = None) -> list[Task]:
    return _deliverable(_aged_parked_queryset(now))


def still_parked(ticket: Ticket, expected_task_id: int) -> bool:
    return bool(_deliverable(_aged_parked_queryset().filter(pk=expected_task_id, ticket_id=ticket.pk)))


def task_pair(task: Task) -> TaskPair:
    return (task.ticket_id, task.pk)


def unclassified_failure(task: Task) -> bool:
    """The persisted reason wins. A halted run may have classified only its last attempt."""
    if task.failure_kind and task.failure_kind != FailureKind.UNCLASSIFIED:
        return False
    last = task.attempts.order_by("-pk").only("failure_kind", "error").first()
    if last and last.error.startswith(VENUE_LIMITED):
        return False
    return (task.failure_kind or (last and last.failure_kind)) == FailureKind.UNCLASSIFIED


def _unclassified_review(task: Task) -> bool:
    if task.ticket.role != Ticket.Role.REVIEWER or task.phase not in REVIEW_PHASES or task.status != Task.Status.FAILED:
        return False
    if task.execution_reason.startswith(_INVESTIGATE):
        return False
    investigated = TaskAttempt.objects.filter(task__ticket=task.ticket, task__execution_reason__startswith=_INVESTIGATE)
    return unclassified_failure(task) and not in_review_window(investigated, task.ticket, task.phase).exists()


def _review_alone(ticket: Ticket, task: Task) -> bool:
    cards = set_aside_cards().filter(parked_task__ticket=ticket)
    return list(cards.values_list("parked_task_id", "dedupe_marker")) == [
        (task.pk, f"{RECOVERY_MARKER_PREFIX}{ticket.pk}:review")
    ]


def investigate_parked_review(task: Task, may_restart: Callable[[Task], bool]) -> bool:
    """Give an unexplained review stop one read-only investigation through normal review admission."""
    if not _unclassified_review(task) or not _review_alone(task.ticket, task):
        return False
    target = review_target_for_task(task)
    if not target or not is_commit_sha(target.head_sha) or read_review_pr_state(task.ticket) != "open":
        return False
    with preread_admission_facts([task.ticket]), transaction.atomic():
        ticket = Ticket.objects.select_for_update().get(pk=task.ticket_id)
        current = ticket.newest_task()
        if (
            current is None
            or current != task
            or not _unclassified_review(current)
            or not _review_alone(ticket, current)
            or ticket.active_wait()
        ):
            return False
        if (
            ticket.issue_url != target.pr_url
            or reviewed_head(ticket.extra) != target.head_sha
            or review_discharged_at(ticket.extra, target.head_sha)
            or not may_restart(current)
            or ticket.tasks.filter(status__in=Task.Status.active()).exists()
        ):
            return False
        result = schedule_external_review(
            ticket, parent_task=current, pr_state="open", reason=f"{_INVESTIGATE} Review {ticket.issue_url}"
        )
        if not isinstance(result, Task):
            return False
        released = result.parent_task_id == task.pk and get_resolver(UNPARK_TICKET)(ticket, _INVESTIGATE) == ["review"]
        if not released:
            transaction.set_rollback(True)
        return released

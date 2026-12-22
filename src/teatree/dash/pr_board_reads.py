"""The rows the PR board reads beside the inventory: owner questions, ticket states, active tasks and review posts."""

from django.db.models import Q

from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.pull_request import PullRequest
from teatree.core.models.review_request_post import ReviewRequestPost
from teatree.core.models.task import Task
from teatree.core.models.ticket import Ticket
from teatree.core.review.pr_next_action import CARD_TEXT_LIMIT
from teatree.dash.task_actions import oldest_pending_phase_tasks

_ACTIVE_TASK_STATES = (Task.Status.PENDING, Task.Status.CLAIMED)
TICKET_FIELDS = ("issue_url", "short_description", "state", "role")
_TASK_FIELDS = ("ticket", "phase", "status", "claimed_by", "claimed_at", "created_at")


def owner_questions(urls: set[str], ticket_ids: set[int]) -> tuple[dict[str, str], dict[int, str]]:
    by_url: dict[str, str] = {}
    by_ticket: dict[int, str] = {}
    questions = DeferredQuestion.objects.filter(
        Q(evidence__pr_url__in=list(urls))
        | Q(evidence__ticket_id__in=list(ticket_ids))
        | Q(parked_task__ticket_id__in=ticket_ids)
        | Q(task_session__ticket_id__in=ticket_ids),
        answered_at__isnull=True,
        dismissed_at__isnull=True,
        audience=DeferredQuestion.Audience.ADMIN_QUESTION,
    ).values_list(
        "question", "evidence__pr_url", "evidence__ticket_id", "parked_task__ticket_id", "task_session__ticket_id"
    )
    for question, url, ticket_id, parked_ticket_id, session_ticket_id in questions:
        text = question[:CARD_TEXT_LIMIT]
        if isinstance(url, str) and url in urls:
            by_url[url] = text
        if isinstance(ticket_id, int) and ticket_id in ticket_ids:
            by_ticket[ticket_id] = text
        linked_ticket_id = parked_ticket_id if parked_ticket_id is not None else session_ticket_id
        if linked_ticket_id in ticket_ids:
            by_ticket[linked_ticket_id] = text
    return by_url, by_ticket


def ticket_state(urls: set[str], rows_by_url: dict[str, PullRequest]) -> tuple[dict[str, Ticket], set[int]]:
    tickets = list(Ticket.objects.filter(issue_url__in=urls).only(*TICKET_FIELDS))
    by_issue_url = {ticket.issue_url: ticket for ticket in tickets if ticket.issue_url}
    ticket_ids = {
        ticket.pk
        for url in urls
        if (ticket := rows_by_url[url].ticket if url in rows_by_url else by_issue_url.get(url))
    }
    return by_issue_url, ticket_ids


def active_tasks(ticket_ids: set[int]) -> tuple[dict[int, Task], dict[int, dict[str, int]]]:
    active = list(
        Task.objects.filter(ticket_id__in=ticket_ids, status__in=_ACTIVE_TASK_STATES)
        .only(*_TASK_FIELDS)
        .order_by("ticket_id", "-pk")
    )
    tasks: dict[int, Task] = {}
    for task in active:
        tasks.setdefault(task.ticket_id, task)
    return tasks, oldest_pending_phase_tasks(active)


def review_posts(urls: set[str]) -> dict[str, ReviewRequestPost]:
    return {post.mr_url: post for post in ReviewRequestPost.objects.awaiting_review().filter(mr_url__in=urls)}

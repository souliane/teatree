"""Which checkout a task runs in: its part's own for a slice of a split ticket, else the ticket's dispatch checkout."""

from pathlib import Path
from typing import TYPE_CHECKING, cast

from django.apps import apps

from teatree.core.modelkit.gate_registry import get_resolver
from teatree.core.modelkit.phases import normalize_phase
from teatree.core.models.e2e_task_target import E2eTaskTarget
from teatree.core.models.review_checkout import queued_repo, review_checkout
from teatree.core.models.review_target import review_target_for_task
from teatree.core.models.self_review import SelfReview
from teatree.core.models.ticket_worktree_checks import worktree_holding

if TYPE_CHECKING:
    from django.db.models import QuerySet

    from teatree.core.models.task import Task
    from teatree.core.models.task_part import TaskPart
    from teatree.core.models.ticket import Ticket
    from teatree.core.models.worktree import Worktree


def task_part(task_pk: int | None) -> "TaskPart | None":
    """The part the task *task_pk* works, or ``None`` for any task that is not a slice of a split ticket."""
    if task_pk is None:
        return None
    part_model = cast("type[TaskPart]", apps.get_model("core", "TaskPart"))
    return part_model.objects.filter(task_id=task_pk).select_related("worktree").first()


def checkout_path_for(ticket: "Ticket", task_pk: int | None = None) -> str:
    """The checkout task *task_pk* runs in: its part's own, never the ticket's; else the ticket's dispatch checkout.

    A part whose checkout is gone has none: it must not fall back to the checkout the other parts are merged into.
    """
    tasks = cast("type[Task]", apps.get_model("core", "Task"))
    task = tasks.objects.filter(pk=task_pk, ticket=ticket).first() if task_pk is not None else None
    return _checkout_path(ticket, task)


def _checkout_path(ticket: "Ticket", task: "Task | None") -> str:
    if task is not None and (target := E2eTaskTarget.read(task.phase, task.execution_reason)) and target.checkout_id:
        worktree = task_checkout_rows(task).first()
        path = worktree.checkout_path if worktree else ""
        return path if path and Path(path).is_dir() else ""
    part = task_part(task.pk if task is not None else None)
    if part is None:
        if task is not None:
            repo = task_review_repo(task)
            if repo or (normalize_phase(task.phase) == "reviewing" and ticket.role == ticket.Role.AUTHOR):
                checkout = review_checkout(ticket, task, repo=repo)
                if checkout and checkout.claims_a_path and Path(checkout.checkout_path).is_dir():
                    return checkout.checkout_path
                if repo:
                    return ""
        root = cast("Path | None", get_resolver("dispatch_worktree_root")(ticket, allow_local=True))
        return str(root) if root is not None else ""
    path = part.worktree.worktree_path if part.worktree is not None else ""
    return path if path and Path(path).is_dir() else ""


def task_review_repo(task: "Task | None") -> str:
    """The repository of an author's review or the coding round it requested."""
    if task is None or task.ticket.role != task.ticket.Role.AUTHOR:
        return ""
    rework = normalize_phase(task.phase) == "coding"
    if rework and task.parent_task_id:
        task = task.parent_task
    if task is None or normalize_phase(task.phase) != "reviewing":
        return ""
    if target := review_target_for_task(task):
        return target.slug
    if repo := queued_repo(task):
        return repo
    if (
        rework
        and (review := SelfReview.of_task(task))
        and review.reviewed_sha
        and (checkout := worktree_holding(task.ticket, review.reviewed_sha))
    ):
        return checkout.repo_path
    return ""


def task_checkout_path(task: "Task") -> str:
    return _checkout_path(task.ticket, task)


def task_checkout_rows(task: "Task") -> "QuerySet[Worktree]":
    """The checkout rows a task may touch: its part's own, or the ticket's own rows (no part's)."""
    worktree_model = cast("type[Worktree]", apps.get_model("core", "Worktree"))
    rows = worktree_model.objects.filter(ticket=task.ticket)
    if (target := E2eTaskTarget.read(task.phase, task.execution_reason)) and target.checkout_id:
        return rows.filter(pk=target.checkout_id)
    part = task_part(task.pk)
    return rows.filter(part=part) if part is not None else rows.filter(part__isnull=True)

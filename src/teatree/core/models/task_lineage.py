from typing import TYPE_CHECKING, NamedTuple

from teatree.core.modelkit.phases import normalize_phase, phase_spellings

if TYPE_CHECKING:
    from collections.abc import Iterator

    from django.db.models import QuerySet

    from teatree.core.models.task import Task


class ReviewRework(NamedTuple):
    first_round: "Task"
    review: "Task"


def ancestor_tasks(task: "Task") -> "Iterator[Task]":
    seen = {task.pk}
    current = task.parent_task
    while current is not None and current.pk not in seen:
        seen.add(current.pk)
        yield current
        current = current.parent_task


def ticket_ancestors(task: "Task") -> "Iterator[Task]":
    for ancestor in ancestor_tasks(task):
        if ancestor.ticket_id != task.ticket_id:
            break
        yield ancestor


def review_rework_lineage(task: "Task") -> ReviewRework | None:
    if normalize_phase(task.phase) != "coding":
        return None
    first_round = task
    for ancestor in ticket_ancestors(task):
        phase = normalize_phase(ancestor.phase)
        if phase == "reviewing":
            return ReviewRework(first_round, ancestor)
        if phase != "coding":
            break
        first_round = ancestor
    return None


def review_rework_tasks(tasks: "QuerySet[Task]", review_pk: int) -> "Iterator[Task]":
    for task in tasks.filter(phase__in=phase_spellings("coding"), parent_task__isnull=False).select_related(
        "parent_task"
    ):
        if (lineage := review_rework_lineage(task)) is not None and lineage.review.pk == review_pk:
            yield task

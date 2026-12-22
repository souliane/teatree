"""Which task of a set is the newest: the one reading every ticket's newest-task question goes through."""

from typing import TYPE_CHECKING

from django.apps import apps
from django.db.models import F, OuterRef, Q, Subquery

from teatree.config.phase_names import REVIEW_PHASES

if TYPE_CHECKING:
    from django.db.models import QuerySet

    from teatree.core.models.task import Task
    from teatree.core.models.ticket import Ticket

_NEWEST_FIRST = (F("created_at").desc(nulls_last=True), "-pk")


def newest_of(tasks: "QuerySet[Task]") -> "Task | None":
    """The newest of *tasks* by creation time, the pk breaking a tie and a missing time counting oldest."""
    return tasks.order_by(*_NEWEST_FIRST).first()


def newest_review_run(ticket: "Ticket") -> "Task | None":
    return newest_of(ticket.tasks.filter(phase__in=REVIEW_PHASES))


def newest_of_its_ticket() -> Q:
    """SQL for a task :func:`newest_of` picks among its own ticket's tasks."""
    siblings = apps.get_model("core", "Task").objects.filter(ticket=OuterRef("ticket"))
    return Q(pk=Subquery(siblings.order_by(*_NEWEST_FIRST).values("pk")[:1]))

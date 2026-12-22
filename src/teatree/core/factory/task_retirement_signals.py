"""Retire, on the save that persists a terminal ticket transition, every open task the new state no longer calls for.

The transition only marks the instance with its name; the ``post_save`` that writes ``state`` retires
in that save's transaction, so a rolled-back save leaves the tasks open. A save that does not write
``state`` keeps the mark for the one that does. The tracker syncs land tickets through a bulk
``merge_extra(also_set=...)`` that fires neither signal; ``merge_extra`` calls :func:`retire_open_tasks` itself.
"""

from django.db.models.signals import post_save
from django_fsm.signals import post_transition

from teatree.core.factory.task_retirement import retire_if_irrelevant
from teatree.core.models import Task, Ticket

TERMINAL_TRANSITIONS = frozenset({"mark_merged", "reconcile_merged", "retrospect", "mark_delivered", "ignore"})
_TRANSITION_MARK = "_teatree_retiring_transition_unsaved"


def retire_open_tasks(ticket_pk: int, *, at: str) -> int:
    """Retire the ticket's open tasks the relevance rule rejects, naming *at*; return how many were rejected."""
    open_tasks = Task.objects.filter(ticket_id=ticket_pk, status__in=Task.Status.active()).select_related("ticket")
    return sum(retire_if_irrelevant(task, at=at) for task in open_tasks.order_by("pk"))


def _mark_a_terminal_transition(*, instance: Ticket, name: str, source: str, target: str, **_kwargs: object) -> None:
    if name in TERMINAL_TRANSITIONS and source != target:
        instance.__dict__[_TRANSITION_MARK] = name


def _retire_on_the_transition_save(
    *, instance: Ticket, update_fields: frozenset[str] | None, **_kwargs: object
) -> None:
    if update_fields is not None and "state" not in update_fields:
        return
    if name := instance.__dict__.pop(_TRANSITION_MARK, None):
        retire_open_tasks(int(instance.pk), at=name)


def connect_task_retirement() -> None:
    post_transition.connect(_mark_a_terminal_transition, sender=Ticket, dispatch_uid="ticket_terminal_marks_retirement")
    post_save.connect(_retire_on_the_transition_save, sender=Ticket, dispatch_uid="ticket_terminal_retires_tasks")

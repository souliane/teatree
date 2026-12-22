"""A part's completion advances nothing by itself: the ticket moves on once the parts are merged into its branch."""

from functools import partial

from django.db import connection, transaction

from teatree.core.factory.stuck_ticket_halt import record_ticket_halt
from teatree.core.models import Task, TaskPart, Ticket
from teatree.core.models.task_checkout import task_part
from teatree.core.task_parts.errors import TaskPartError
from teatree.core.task_parts.integrate import integrate_parts
from teatree.utils.git_replay import fresh_git_reads


def ready_to_advance(task: Task, ticket: Ticket) -> bool:
    """``True`` when the ticket has no open part, or *task* is the last open part's and the parts are now merged."""
    part = task_part(task.pk)
    if part is not None and part.integrated_at is not None:
        return True
    open_parts = TaskPart.objects.open_for(ticket)
    if part is None:
        return not open_parts.exists()
    if any(open_part.waiting_on() for open_part in open_parts):
        return False
    if connection.in_atomic_block:
        transaction.on_commit(partial(_advance_committed_parts, task.pk))
        return False
    try:
        integrate_parts(ticket)
    except TaskPartError as refused:
        record_ticket_halt(ticket, reason=f"the parts cannot be merged into the ticket branch: {refused}")
        return False
    return True


@fresh_git_reads()
def _advance_committed_parts(task_pk: int) -> None:
    task = Task.objects.select_related("ticket").get(pk=task_pk)
    if task.status != Task.Status.COMPLETED:
        return
    if TaskPart.objects.open_for(task.ticket).exists():
        try:
            integrate_parts(task.ticket)
        except TaskPartError as refused:
            record_ticket_halt(task.ticket, reason=f"the parts cannot be merged into the ticket branch: {refused}")
            return
    with task.ticket.read_git_before_completing(task.phase):
        task._apply_phase_transition()  # noqa: SLF001 — replay the model transition after its completion commits

"""Which task an answer to an owner question resumes: the one home every resume reads."""

import logging

from teatree.core.modelkit.owner_decision import PLANNING_MARKER, planning_marker_ticket_pk
from teatree.core.modelkit.phases import phase_spellings
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.errors import TaskMintRefusedError
from teatree.core.models.newest_task import newest_of
from teatree.core.models.task import Task
from teatree.core.models.task_handoff import schedule_resume

logger = logging.getLogger(__name__)


def task_an_answer_resumes(row: DeferredQuestion) -> Task | None:
    """The task *row*'s answer resumes: the one it parks, else the planning run a planning card's answer redoes."""
    return task_resumed_as_the_answer_lands(row) or _planning_run_redone_on(row)


def task_resumed_as_the_answer_lands(row: DeferredQuestion) -> Task | None:
    """The task parked on *row*: a planning run is redone only once an admin's answer is applied to its ticket."""
    return row.parked_task


def resume_as_the_answer_lands(row: DeferredQuestion, *, answer: str) -> Task | None:
    """Resume the task parked on *row* with *answer*; ``None`` when none waits or it may not be resumed."""
    if (waiting := task_resumed_as_the_answer_lands(row)) is None:
        return None
    try:
        return schedule_resume(waiting, answer=answer, question=row.question)
    except TaskMintRefusedError:
        logger.warning("Answer to question %s kept; task was not resumed", row.pk)
        return None


def _planning_run_redone_on(row: DeferredQuestion) -> Task | None:
    if not row.dedupe_marker.startswith(PLANNING_MARKER):
        return None
    ticket_pk = planning_marker_ticket_pk(row.dedupe_marker)
    if ticket_pk is None and row.task_session is not None:
        ticket_pk = row.task_session.ticket_id
    if ticket_pk is None:
        return None
    return newest_of(Task.objects.filter(ticket_id=ticket_pk, phase__in=phase_spellings("planning")))

"""Apply the per-phase repair budget before returning a task to the queue."""

from functools import partial
from typing import TYPE_CHECKING

from teatree.core.forge_url import is_loop_row_url
from teatree.core.modelkit.failure_stalls import stall_fingerprints
from teatree.core.modelkit.phases import normalize_phase
from teatree.core.models.stall_escalation import stall_facts
from teatree.core.models.task_repair_queries import phase_attempts, ticket_phase_observations
from teatree.core.repair_loop import MaxIterationsExceeded, adjacent_work_attempts, reoffer_verdict, requeue_verdict

if TYPE_CHECKING:
    from teatree.core.models.task import Task


def check_requeue_allowed(task: "Task", *, displaced: bool = False) -> None:
    """Raise when the re-offer, stall, or iteration budget is exhausted; a displaced claim skips only the last."""
    phase = normalize_phase(task.phase)
    reoffer_verdict(ticket_id=task.ticket_id, phase=phase, reclaim_count=task.reclaim_count)
    attempts = phase_attempts(task)
    adjacent = adjacent_work_attempts(attempts, ticket_phase_observations(task.ticket_id, phase))
    last_two = stall_fingerprints((a.failure_kind, a.error_fingerprint) for a in adjacent)
    try:
        requeue_verdict(
            ticket_id=task.ticket_id,
            phase=phase,
            iteration_count=len(attempts),
            last_two_fingerprints=last_two,
            ticket=task.ticket,
            stall_facts=partial(stall_facts, attempts),
        )
    except MaxIterationsExceeded:
        if not (displaced or is_loop_row_url(task.ticket.issue_url, own_turns=True)):
            raise

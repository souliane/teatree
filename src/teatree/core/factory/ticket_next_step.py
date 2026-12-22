"""The next phase task an author ticket's state calls for, minted through the FSM seams within the repair budget."""

from functools import partial

from teatree.core.modelkit.failure_stalls import stall_fingerprints, stall_kinds
from teatree.core.modelkit.phases import normalize_phase
from teatree.core.modelkit.task_failure_taxonomy import LEASE_EXPIRED_PREFIX
from teatree.core.models import Task, TaskAttempt, Ticket
from teatree.core.models.errors import InvalidTransitionError, NoCurrentPlanError
from teatree.core.models.stall_escalation import stall_facts
from teatree.core.models.task_repair_queries import ticket_phase_iterations, ticket_phase_observations
from teatree.core.repair_loop import (
    IterationStalled,
    MaxIterationsExceeded,
    RepairHalt,
    adjacent_work_attempts,
    max_phase_iterations,
    requeue_verdict,
)


def schedule_for_state(ticket: Ticket) -> Task:
    state = ticket.state
    if state == Ticket.State.WORK_STARTED:
        return ticket.schedule_planning()
    if state == Ticket.State.PLAN_RECORDED:
        return schedule_planned_work_or_reaffirm(ticket)
    if state == Ticket.State.CODED:
        return ticket.schedule_testing()
    if state == Ticket.State.TESTED:
        return ticket.schedule_review()
    return ticket.schedule_shipping()


def schedule_planned_work_or_reaffirm(ticket: Ticket) -> Task:
    """Coding on a current plan; on a stale one, a planning pass that reaffirms or re-plans it, within budget."""
    try:
        return ticket.schedule_planned_work()
    except NoCurrentPlanError as exc:
        if halt := budget_halt_reason(ticket, phase="planning"):
            raise InvalidTransitionError(halt.notice) from exc
        return ticket.schedule_plan_reaffirm(refusal=str(exc))


def budget_halt_reason(ticket: Ticket, *, phase: str) -> RepairHalt | None:
    """Return the loud halt reason if the work or lease-reap bound is spent."""
    attempts = ticket_phase_iterations(ticket.pk, phase)
    observations = ticket_phase_observations(ticket.pk, phase)
    work_ids = {attempt.pk for attempt in attempts}
    lease_reaps = 0
    for attempt in reversed(observations):
        if attempt.pk in work_ids:
            break
        lease_reaps += attempt.error.startswith(LEASE_EXPIRED_PREFIX)
    if lease_reaps >= max_phase_iterations(ticket, normalize_phase(phase)):
        return RepairHalt(
            f"phase {normalize_phase(phase)!r} on ticket {ticket.pk} had "
            f"{lease_reaps} lease reaps since its last work attempt"
        )
    adjacent = adjacent_work_attempts(attempts, observations)
    last_two = stall_fingerprints((a.failure_kind, a.error_fingerprint) for a in adjacent)
    try:
        requeue_verdict(
            ticket_id=ticket.pk,
            phase=normalize_phase(phase),
            iteration_count=len(attempts),
            last_two_fingerprints=last_two,
            last_two_deterministic_kinds=_deterministic_kinds(adjacent),
            ticket=ticket,
            stall_facts=partial(stall_facts, attempts),
        )
    except (MaxIterationsExceeded, IterationStalled) as exc:
        return exc.halt
    return None


def _deterministic_kinds(attempts: list[TaskAttempt]) -> list[str]:
    """The last two attempts' failure kinds, keeping only the NAMED deterministic ones.

    Which kinds survive is the taxonomy's call, not this sweep's: :func:`stall_kinds` is
    the one place an environmental, unnamed or CAUSELESS kind is withheld, so it cannot be
    dropped on one repair path and compared on another.
    """
    return stall_kinds(a.failure_kind for a in attempts[-2:])

"""The one mint of a phase ``Task``: every scheduler, ``tasks create`` and the dashboard create through it.

A domain-layer leaf (touches only ``teatree.core`` models) so the loop's persistence
modules and ``teatree.core.escalation.raise_card`` can dispatch a Task without reaching
across a layer boundary; the models reach it through the ``mint_task`` resolver.
"""

import logging
from collections.abc import Callable

from django.db import transaction

from teatree.core.models import Session, Task, TaskIrrelevantError, TaskMintRefusedError, Ticket
from teatree.core.models.blocked_step import refuse_parked_mint
from teatree.core.models.plan_decision import irrelevance_of, refuse_non_work_item_mint, refuse_unplanned_mint
from teatree.core.models.task_mint_result import MintResult
from teatree.core.models.ticket_start_record import refuse_unapproved_start
from teatree.core.models.ticket_wanted_record import wanted_refusal

logger = logging.getLogger(__name__)


def open_task_in_phase(ticket: Ticket, *, phase: str) -> Task | None:
    # Audit: match any accepted phase spelling (short verb or
    # gerund) via the shared SSOT helper, not a raw ``phase=phase``
    # filter that would miss a short-verb ``code`` task and let the
    # caller create a duplicate.
    return Task.objects.pending_in_phase(phase).filter(ticket=ticket).first()


def has_open_task(ticket: Ticket, *, phase: str) -> bool:
    return open_task_in_phase(ticket, phase=phase) is not None


def has_open_work(ticket: Ticket, *, phase: str) -> bool:
    """An open *phase* task, or the open planning task an unplanned *phase* was routed to."""
    return has_open_task(ticket, phase=phase) or has_open_task(ticket, phase="planning")


@transaction.atomic
def _locked_row(ticket: Ticket) -> Ticket:
    """*ticket*'s row, locked until the caller's transaction ends."""
    return Ticket.objects.select_for_update().get(pk=ticket.pk)


def refuse_mint(candidate: Task, *, lock: bool = False, admin_message: bool = False) -> Task | None:
    """What a mint answers before it writes: a refusal raised, the task in flight returned, or ``None`` to create.

    With *lock*, the ticket's row is locked once the wanted check, which may read the forge and git, has run, and the
    wait is read on the locked row; :func:`mint_task` holds that lock through the create.
    """
    ticket, phase = candidate.ticket, candidate.phase
    refuse_non_work_item_mint(ticket, phase=phase)
    refuse_unapproved_start(ticket, phase=phase, admin_message=admin_message)
    refuse_parked_mint(ticket, phase=phase)
    not_wanted = wanted_refusal(ticket, phase=phase)
    (_locked_row(ticket) if lock else ticket).refuse_waiting_work(phase=phase)
    if not_wanted is not None:
        raise TaskMintRefusedError(not_wanted)
    in_flight = Task.objects.in_flight_for_phase(ticket.overlay, phase).filter(ticket=ticket).order_by("pk").first()
    if in_flight is not None and not ticket.is_standing_conversation():
        return in_flight
    if (refusal := irrelevance_of(candidate)) is not None:
        raise TaskIrrelevantError(refusal)
    refuse_unplanned_mint(ticket, phase=phase, task=candidate)
    return None


def mint_task(
    candidate: Task,
    *,
    open_session: Callable[[], Session],
    refuse_completed_input: bool = False,
    admin_message: bool = False,
) -> MintResult:
    """Create the *phase* task of *ticket*, or return the one already in flight.

    The check and the create share one ``atomic`` block under the ticket's row lock, so a
    concurrent tick cannot pass the same check, and *open_session* runs only for a
    create, so a deduped call leaves no orphan ``Session``. A FAILED or COMPLETED task never
    suppresses automatic progression. Operator enqueue can refuse an unchanged, durable result. A task the
    relevance rule would retire at once, an implementing phase with no plan decision, a ticket no
    admin approved starting, one parked on a blocked step, or one under a recorded wait, is refused with
    ``TaskMintRefusedError`` before anything is written.
    """
    ticket, phase, reason = candidate.ticket, candidate.phase, candidate.execution_reason
    with transaction.atomic():
        if (in_flight := refuse_mint(candidate, lock=True, admin_message=admin_message)) is not None:
            logger.info("Reused in-flight %s task %s of ticket %s", phase, in_flight.pk, ticket.pk)
            return MintResult(in_flight, "in_flight")
        from teatree.core.models.task_input_key import finished_same_input, input_key

        key = input_key(ticket, phase=phase, reason=reason)
        if refuse_completed_input and (finished := finished_same_input(ticket, key=key, reason=reason)) is not None:
            return MintResult(finished, "completed")
        task = Task.objects.create(
            ticket=ticket,
            session=open_session(),
            phase=phase,
            loop_duty=candidate.loop_duty,
            subject=candidate.subject,
            execution_reason=reason,
            parent_task=candidate.parent_task,
            input_key=key,
        )
        return MintResult(task, "created")


def create_phase_task(ticket: Ticket, *, phase: str, agent_id: str, reason: str) -> Task:
    """The row :func:`mint_task` answers with on a fresh session, for the dispatchers that need a task to point at."""

    def fresh_session() -> Session:
        return Session.objects.create(ticket=ticket, agent_id=agent_id)

    candidate = Task(ticket=ticket, phase=phase, execution_reason=reason)
    return mint_task(candidate, open_session=fresh_session).task

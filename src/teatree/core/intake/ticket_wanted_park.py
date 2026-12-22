"""What happens to a ticket the pre-start check finds not wanted on confirmed facts: parked, logged and carded.

The admin's "Work on it anyway" on that card overrules the verdict, expedites the ticket and queues its planning.
"""

import logging

from teatree.core.intake.ticket_assessment import stored_assessment
from teatree.core.issue_writes.due_date_write import ExpediteRefusedError, expedite
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.task import Task
from teatree.core.models.ticket import Ticket
from teatree.core.models.ticket_wanted_record import LEAVE_PARKED, WORK_ANYWAY, overrule, stored_verdict, wanted_refusal
from teatree.types import TICKET_NOT_WANTED_CARD

logger = logging.getLogger(__name__)


def park_if_not_wanted(ticket: Ticket) -> str | None:
    """Why *ticket* gets no planning task, after its card is raised; ``None`` when it is wanted or undecided."""
    if (not_wanted := wanted_refusal(ticket)) is None:
        return None
    logger.info("Ticket %s gets no planning task: %s", ticket.pk, not_wanted)
    _ask_admin(ticket)
    return not_wanted


def _ask_admin(ticket: Ticket) -> None:
    """Raise at most one card per parked ticket, with the check's four answers."""
    from teatree.core.escalation.raise_card import EscalationFacts, SituationKind, raise_card

    verdict = stored_verdict(ticket)
    if verdict is None:
        return
    facts = EscalationFacts(
        situation_kind=SituationKind.TICKET_NOT_WANTED,
        dedupe_marker=f"{TICKET_NOT_WANTED_CARD}{ticket.pk}",
        checked=stored_assessment(ticket, verdict).lines(),
        blocker="A wrong verdict would hide work that is still needed, so the ticket is parked until you decide.",
        subject=f"{TICKET_NOT_WANTED_CARD}{ticket.pk}",
        ticket=ticket,
    )
    raise_card(facts, decision=AdminDecision.PRODUCT_SCOPE)


def apply_answer(row: DeferredQuestion) -> bool:
    """Act on an admin's answer once: work on it anyway overrules and plans; leave it parked changes nothing."""
    if not row.answered_by_an_admin or row.applied_at is not None:
        return False
    choice, _, intent = row.answer_text.strip().partition("\n")
    if choice.strip() not in {LEAVE_PARKED, WORK_ANYWAY}:
        return False
    ticket = Ticket.objects.filter(pk=row.dedupe_marker.removeprefix(TICKET_NOT_WANTED_CARD)).first()
    if ticket is not None and choice.strip() == WORK_ANYWAY:
        _work_on_it_anyway(ticket, intent=intent.strip(), card=row)
    return True


def _work_on_it_anyway(ticket: Ticket, *, intent: str, card: DeferredQuestion) -> None:
    overrule(ticket, by=f"question #{card.pk}")
    try:
        expedite(ticket, enabled=True, source="wanted_override", by="")
    except ExpediteRefusedError as refusal:
        logger.warning("Ticket %s is worked on but not expedited: %s", ticket.pk, refusal)
    if Task.objects.filter(ticket=ticket, status__in=Task.Status.active()).exists():
        return
    if ticket.state == Ticket.State.WORK_STARTED:
        ticket.schedule_planning(intent=intent)
    else:
        ticket.begin_planning_if_early_author(intent=intent)

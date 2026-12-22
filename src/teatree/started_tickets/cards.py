"""Cards raised before a started ticket's evidence was read: decided now, or asked again with that evidence."""

import logging

from django.utils import timezone

from teatree.core.intake.ticket_assessment import assessment_before_asking
from teatree.core.intake.ticket_carry_on import CarryOn, carry_on
from teatree.core.models import Ticket
from teatree.started_tickets import asks, delivery, phases
from teatree.started_tickets.ladder import apply_answer

logger = logging.getLogger(__name__)


def take_over_card(ask: asks.Ask, evidence: delivery.Evidence) -> str:
    """A card raised before its evidence was read is asked again only for a business call, otherwise decided now."""
    if ask.kind is asks.AskKind.CANCEL and evidence.owner_choice:
        return refresh_card(ask, evidence)
    ticket = Ticket.objects.get(pk=ask.ticket_pk)
    phase = phases.implied_phase(ticket)
    if phase is None:
        return f"none: question #{ask.question.pk} names no phase to carry on; it is read again on the next tick"
    decision = carry_on(ticket)
    if decision is CarryOn.WAIT:
        return f"none: question #{ask.question.pk} waits for the check before carrying on"
    if decision is CarryOn.HOLD:
        return refresh_card(ask, evidence)
    delivery.close_card(
        ask.question,
        "decided by the factory from the ticket's evidence",
        line="Closed by the factory: it carries the work on from what it found.",
    )
    default = asks.DEFAULT_ANSWER[ask.kind]
    return apply_answer(ticket, default.value, phase=phase, source=ask.question, evidence=evidence)


def refresh_card(ask: asks.Ask, evidence: delivery.Evidence) -> str:
    """A card raised before its evidence was read is closed and asked again with that evidence and its default."""
    old = ask.question
    problem = str(old.evidence.get("failure") or old.question)
    ticket = Ticket.objects.get(pk=ask.ticket_pk)
    if (assessment := assessment_before_asking(ticket)) is None:
        return f"question #{old.pk} is asked again once the check before asking is done"
    delivery.close_card(
        old,
        "asked again with the ticket's evidence",
        line="Closed by the factory: a new card asks this again with what the factory found.",
    )
    asking = asks.Asking(
        ask.anchor_pk,
        problem,
        timezone.now(),
        assessment=assessment,
        diagnostics=str(old.evidence.get(asks.DIAGNOSTICS_KEY, "")),
    )
    question = asks.record_evidenced_ask(ticket, ask.kind, asking, evidence=evidence)
    if question.pk == old.pk:
        logger.warning("Question %s could not be asked again with its evidence", old.pk)
        return f"closed question #{old.pk}; it could not be asked again"
    return f"asked question #{old.pk} again with its evidence as question #{question.pk}"

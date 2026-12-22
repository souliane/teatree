"""Work that goes on with no card runs the check before asking first, and its ticket keeps what the check found."""

from enum import StrEnum

from teatree.core.intake.ticket_assessment import assessment_before_asking
from teatree.core.intake.untrusted_fence import verbatim_fencing
from teatree.core.models import Ticket
from teatree.core.models.ticket_wanted_record import is_judged, refusing_verdict

#: The key of the check last written on the ticket's context by work that went on with no card.
NOTED_KEY = "assessment_noted"


class CarryOn(StrEnum):
    """What work that goes on with no card does after the check: go on, wait for it, or hold for an admin."""

    GO = "go"
    WAIT = "wait"
    HOLD = "hold"


def carry_on(ticket: Ticket) -> CarryOn:
    """The check before work goes on with no card: a confirmed not-wanted verdict holds it for an admin's card.

    Any other verdict lets the work go on, and what the check found is written once on the ticket's context.
    """
    if not is_judged(ticket):
        return CarryOn.GO
    if (assessment := assessment_before_asking(ticket)) is None:
        return CarryOn.WAIT
    current = Ticket.objects.get(pk=ticket.pk)
    if refusing_verdict(current) is not None:
        return CarryOn.HOLD
    extra = current.extra if isinstance(current.extra, dict) else {}
    if extra.get(NOTED_KEY) != assessment.verdict.key:
        found = verbatim_fencing().fence("check before carrying on", " ".join(assessment.lines()))
        current.append_context(f"Check before carrying on: {assessment.verdict.in_words}; what it found:\n{found}")
        current.merge_extra(set_keys={NOTED_KEY: assessment.verdict.key})
    return CarryOn.GO

"""Every decision already recorded for a ticket, from every place the factory records one.

A step asks the owner only after reading these: the owner's answers on the ticket, the grants in scope, and the
overlay's own decision documents (its ``decision_source_lines`` hook, read once here and never in a step's prompt).
Each decision names its source, so a step that settles on one records where it read it and a card names the
sources it read. A document is reference material written by people: only the owner's answers and grants are their
recorded orders, and a decision says which of the two it is.
"""

from dataclasses import dataclass

from django.core.exceptions import ImproperlyConfigured

from teatree.core.modelkit.owner_decision import ADMIN_RAISABLE_DECISIONS, AdminDecision
from teatree.core.models import DeferredQuestion, Ticket
from teatree.core.models.owner_grant import OwnerGrant
from teatree.core.overlay_loader import get_overlay_for_ticket
from teatree.core.owner_grant_subjects import ticket_subjects

MAX_ANSWERS = 3
MAX_FIELD_CHARS = 400


@dataclass(frozen=True, slots=True)
class RecordedDecision:
    """One decision and the place it was read from."""

    source: str
    question: str
    answer: str
    owner_recorded: bool = True

    @property
    def said(self) -> str:
        return f"{self.question} -> {self.answer}" if self.question else self.answer


def recorded_decisions(ticket: Ticket, *, kind: AdminDecision | None = None) -> list[RecordedDecision]:
    """The answers on *ticket* (of *kind*, else any), the grants in scope, then the overlay's documents."""
    kinds = (kind,) if kind is not None else ADMIN_RAISABLE_DECISIONS
    answers = DeferredQuestion.objects.owner_answers_on_ticket(ticket.pk, *kinds)[:MAX_ANSWERS]
    decisions = [
        RecordedDecision(f"card {row.pk}", row.question[:MAX_FIELD_CHARS], row.answer_text[:MAX_FIELD_CHARS])
        for row in answers
    ]
    if kind is None:
        decisions += [_grant_decision(grant) for grant in OwnerGrant.objects.in_scope(ticket_subjects(ticket))]
    return [*decisions, *_document_decisions(ticket)]


def _grant_decision(grant: OwnerGrant) -> RecordedDecision:
    scope = f"gates: {', '.join(grant.gates)}; subject: {grant.subject or 'every subject'}"
    mark = "" if grant.quote_found else " [quote not found in its source]"
    return RecordedDecision(f"Owner grant {grant.pk} ({grant.source}; {scope})", "", f'"{grant.quote}"{mark}')


def _document_decisions(ticket: Ticket) -> list[RecordedDecision]:
    try:
        overlay = get_overlay_for_ticket(ticket)
    except (ImproperlyConfigured, ValueError):
        return []
    hook = overlay.decision_source_lines
    return (
        [RecordedDecision(source, "", text[:MAX_FIELD_CHARS], owner_recorded=False) for source, text in hook(ticket)]
        if hook
        else []
    )

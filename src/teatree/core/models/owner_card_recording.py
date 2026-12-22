"""How a card is recorded: the subject it names, and the overlay it is raised in, read back from its context."""

from collections.abc import Mapping
from dataclasses import replace
from typing import TYPE_CHECKING

from teatree.config.resolution import resolved_overlay_name
from teatree.core.modelkit.plain_sentence import fitted_card
from teatree.core.modelkit.question_card import QuestionCard
from teatree.core.models.owner_card_subject import TicketReferences, merge_request_subject, ticket_subject
from teatree.core.models.pull_request import PullRequest
from teatree.core.models.ticket import Ticket
from teatree.utils.pr_ref import PrRef
from teatree.utils.url_slug import pr_ref_from_url

if TYPE_CHECKING:
    from teatree.core.models.deferred_question import DeferredQuestion
    from teatree.core.models.session import Session
    from teatree.core.models.task import Task

#: The case-data key every card no task waits on carries its overlay under; an empty value is always asked.
OVERLAY_KEY = "overlay"
MISSING_SUBJECT = "the card names no subject: pass the merge request, issue, ticket or factory matter it is about"


def _request_overlay(ref: PrRef | None) -> str:
    row = PullRequest.objects.recording_rows(ref).first() if ref is not None else None
    return row.ticket.overlay if row is not None else ""


def card_with_subject(card: QuestionCard, ticket: Ticket | None, *, overlay: str | None = None) -> QuestionCard:
    if card.about is None and ticket is not None:
        card = replace(card, about=ticket_subject(ticket))
    if card.about is not None and pr_ref_from_url(card.about.url) is not None:
        scope = ticket.overlay if ticket is not None else overlay
        resolved = merge_request_subject(card.about.url, card.about.title, head=card.about.head, overlay=scope)
        card = replace(card, about=replace(resolved, colleague=resolved.colleague or card.about.colleague))
    return card


def recorded_card(
    card: QuestionCard, ticket: Ticket | None, *, context: Mapping[str, object] | None = None
) -> QuestionCard:
    overlay = ticket.overlay if ticket is not None else _context_overlay(context)
    card = card_with_subject(card, ticket, overlay=overlay)
    if card.about is not None and (titled := TicketReferences.with_titles(card.about.title, overlay=overlay or "")):
        card = replace(card, about=replace(card.about, title=titled))
    return fitted_card(card)


class CardContext:
    @staticmethod
    def case_data(row: "DeferredQuestion") -> Mapping[str, object]:
        context = row.evidence.get("private_context") if isinstance(row.evidence, dict) else None
        return context if isinstance(context, dict) else {}

    @classmethod
    def overlay(cls, row: "DeferredQuestion") -> str:
        return _context_overlay(cls.case_data(row)) or ""


def _context_overlay(context: Mapping[str, object] | None) -> str | None:
    overlay = context.get(OVERLAY_KEY) if context is not None else None
    return overlay if isinstance(overlay, str) else None


def with_card_overlay(
    context: Mapping[str, object] | None,
    card: QuestionCard | None,
    *,
    waiting: "Task | Session | None",
    step_task: "Task | None",
) -> Mapping[str, object] | None:
    """A card no task waits on names its merge request's overlay, else the one it was raised in, unless given one."""
    if card is None or waiting is not None or (context is not None and OVERLAY_KEY in context):
        return context
    if step_task is not None:
        overlay = step_task.ticket.overlay
    elif card.about is not None and (delivering := _request_overlay(pr_ref_from_url(card.about.url))):
        overlay = delivering
    else:
        overlay = resolved_overlay_name(None)
    return {**(context or {}), OVERLAY_KEY: overlay} if overlay else context


def subject_refusal(card: QuestionCard) -> list[str]:
    return [MISSING_SUBJECT] if card.about is None else []

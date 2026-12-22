"""One admin card for every reviewed ticket held past the stuck-ticket bound with a change no merged request carried.

The settler raises it once per pass from durable state, never while an earlier one is pending, and never about a
ticket an answered card already named. The admin's ``Ship them`` is read back by the settler as a release.
"""

import hashlib
import logging
from datetime import datetime, timedelta

from django.db.models import QuerySet
from django.utils.dateparse import parse_datetime

from teatree.core.asking.ladder import ask
from teatree.core.intake.fix_first import stuck_idle_hours
from teatree.core.modelkit.answer_text import answered_with
from teatree.core.modelkit.card_subject import CardSubject
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.modelkit.plain_sentence import shortened
from teatree.core.modelkit.question_card import (
    MAX_CARD_TITLE_CHARS,
    MAX_CHECKED_FACTS,
    MAX_SENTENCE_CHARS,
    CardOption,
    QuestionCard,
)
from teatree.core.models.deferred_question import DeferredQuestion, DeferredQuestionError
from teatree.core.models.owner_card_subject import ticket_title
from teatree.core.models.question_subject import (
    HELD_REVIEW_MARKER_PREFIX,
    HELD_SET_MARKER_PREFIX,
    HELD_TICKETS_KEY,
    HeldReviewHold,
    held_review_holds,
)
from teatree.core.models.shipping_hold import held_author_tickets, shipping_hold_of
from teatree.core.models.ticket import Ticket

SHIP_THEM = "Ship them"
CODE_THEM_AGAIN = "Code them again"
#: The release reason the settler records when the admin's answer ships the hold.
ADMIN_SHIPS = "the admin chose to ship it"
#: The reason the settler records when the admin's answer sends the hold back to coding.
ADMIN_RECODES = "unshipped change the admin sent back to coding"
_QUESTION = "Should I open merge requests for the reviewed tickets that still hold changes nothing has shipped?"
logger = logging.getLogger(__name__)

__all__ = [
    "HELD_REVIEW_MARKER_PREFIX",
    "SHIP_THEM",
    "admin_chose_to_recode",
    "admin_chose_to_ship",
    "ask_about_overdue_holds",
]


def hold_card_after() -> timedelta:
    """How long a hold waits before the admin is asked: the stuck-ticket sweep's own bound."""
    return timedelta(hours=stuck_idle_hours())


def _held_at(ticket: Ticket) -> datetime | None:
    hold = shipping_hold_of(ticket)
    return parse_datetime(str(hold.get("held_at") or "")) if hold is not None else None


def _set_cards() -> QuerySet[DeferredQuestion]:
    return DeferredQuestion.objects.filter(dedupe_marker__startswith=HELD_SET_MARKER_PREFIX)


def _decided(cards: QuerySet[DeferredQuestion]) -> QuerySet[DeferredQuestion]:
    """Answers the card's decision reads: the admin's, or a delegate's, since the card's kind is delegable."""
    stale = (DeferredQuestion.ResolvedVia.STALE, DeferredQuestion.ResolvedVia.UNRESOLVED)
    return cards.filter(answered_at__isnull=False).exclude(resolved_via__in=stale)


def _named(card: DeferredQuestion) -> set[tuple[int, str]]:
    """The ``(ticket pk, held at)`` pairs *card* asked about: an answer binds to those holds, never a later one."""
    return {(pair["pk"], pair["held_at"]) for pair in held_review_holds(card)}


def _hold_key(ticket: Ticket) -> tuple[int, str]:
    return ticket.pk, str((shipping_hold_of(ticket) or {}).get("held_at") or "")


def _unshipped_fact(ticket: Ticket) -> str:
    """The ticket's title as its link label, so the link costs nothing against the checked-fact limit."""
    url = ticket.issue_url if ticket.issue_url.startswith(("https://", "http://")) else ""
    title = shortened(ticket_title(ticket) or "An untitled ticket", MAX_CARD_TITLE_CHARS, whole_at=url)
    found = str((shipping_hold_of(ticket) or {}).get("unshipped") or "")
    where = f"its {found}" if found.startswith("branch ") else "a local checkout"
    if len(title) + len(_held_changes(where)) > MAX_SENTENCE_CHARS:
        where = "its branch"
    return f"{CardSubject.issue(url, title).link()}{_held_changes(where)}"


def _held_changes(where: str) -> str:
    return f": {where} holds changes no merged request carried."


def hold_card(tickets: list[Ticket]) -> tuple[str, QuestionCard]:
    """The question and card for *tickets*, in plain words."""
    hours = int(hold_card_after().total_seconds() // 3600)
    facts = [_unshipped_fact(ticket) for ticket in tickets]
    if len(facts) > MAX_CHECKED_FACTS:
        facts = [*facts[: MAX_CHECKED_FACTS - 1], f"And {len(facts) - MAX_CHECKED_FACTS + 1} more held tickets."]
    card = QuestionCard(
        decision=AdminDecision.PRODUCT_SCOPE,
        checked=tuple(facts),
        blocker="Nothing opens their merge requests while they are held.",
        why=f"They passed their own review more than {hours} hours ago and still hold changes nothing has shipped.",
        options=(
            CardOption(
                CODE_THEM_AGAIN,
                "I send each ticket back to coding, so an agent commits the change or removes it.",
                recommended=True,
            ),
            CardOption(SHIP_THEM, "I start their shipping step, which opens a merge request that can still be closed."),
        ),
        if_unanswered="I bump this card until you answer, and I reread each ticket's work every fifteen minutes.",
        about=CardSubject.factory("Reviewed tickets that still hold unshipped changes"),
    )
    return _QUESTION, card


def ask_about_overdue_holds(now: datetime) -> DeferredQuestion | None:
    """Raise the one card for every overdue hold with a change to ship; ``None`` when none is due or one is pending."""
    if _set_cards().filter(answered_at__isnull=True, dismissed_at__isnull=True).exists():
        return None
    asked = {hold for card in _decided(_set_cards()) for hold in _named(card)}
    tickets = [
        ticket
        for ticket in held_author_tickets().order_by("pk")
        if (shipping_hold_of(ticket) or {}).get("unshipped")
        and (held_at := _held_at(ticket)) is not None
        and now - held_at >= hold_card_after()
        and _hold_key(ticket) not in asked
    ]
    if not tickets:
        return None
    holds = [HeldReviewHold(pk=pk, held_at=held_at) for pk, held_at in map(_hold_key, tickets)]
    marker = f"{HELD_SET_MARKER_PREFIX}{hashlib.sha256(repr(holds).encode()).hexdigest()[:16]}"
    question, card = hold_card(tickets)
    try:
        return ask(question, card=card, marker=marker, private_context={HELD_TICKETS_KEY: holds}).row
    except DeferredQuestionError:
        logger.exception("held-review admin card refused for tickets %s", [ticket.pk for ticket in tickets])
        return None


def _answered_on_a_card_naming(ticket: Ticket, answer: str) -> bool:
    held_at = _held_at(ticket)
    answered = _decided(_set_cards()).filter(answered_with([answer]))
    return held_at is not None and any(
        _hold_key(ticket) in _named(card) and card.answered_at is not None and card.answered_at >= held_at
        for card in answered
    )


def admin_chose_to_ship(ticket: Ticket) -> bool:
    """Whether the admin answered ship on a card naming *ticket*."""
    return _answered_on_a_card_naming(ticket, SHIP_THEM)


def admin_chose_to_recode(ticket: Ticket) -> bool:
    return _answered_on_a_card_naming(ticket, CODE_THEM_AGAIN)

"""The start card's options, and how an admin's answer reads as one: spelled alone, else by a model's reading."""

import functools
import logging
from collections.abc import Callable
from enum import StrEnum

from django.db import transaction

from teatree.core.factory.report import UnreportedError
from teatree.core.intake.ticket_assessment import Recommendation
from teatree.core.modelkit.answer_text import bare_answer
from teatree.core.modelkit.gate_registry import CARD_OPTION_READING, get_resolver
from teatree.core.modelkit.question_card import CardOption
from teatree.core.models import DeferredQuestion
from teatree.llm.credentials import CredentialError
from teatree.types import START_TICKET_CARD

logger = logging.getLogger(__name__)

#: The option an answer was read as, "" when a model read none; the admin's words themselves are never kept here.
READ_KEY = "start_answer_read"
#: The ticket a start card asks about.
TICKET_KEY = "start_ticket"
_DESCRIPTIONS = {
    "yes, start": "I begin planning it now.",
    "not now": "I start nothing and ask you again in 24 hours.",
    "never": "I ignore it for good; an issue you or the factory filed is also closed.",
    "on hold": "I set it aside and ask nothing more; the issue stays open.",
}


class Verb(StrEnum):
    YES = "yes, start"
    NOT_NOW = "not now"
    NEVER = "never"
    ON_HOLD = "on hold"
    REFINE = "refine"

    @classmethod
    def of(cls, text: str, *, refine: bool = False) -> "Verb | None":
        """The option a reply spells alone, as its label or one word; any longer reply is a model's to read."""
        verb = _SPELLED_ALONE.get(" ".join(bare_answer(text).split()))
        return None if verb is cls.REFINE and not refine else verb

    @classmethod
    def read(cls, row: DeferredQuestion) -> "Verb | None":
        """The option the answer spells alone, else the one a model reads it as, once; ``None`` when neither does."""
        refine = any(option.label == cls.REFINE for option in CardOption.parse_all(row.options_json))
        if (verb := cls.of(row.answer_text, refine=refine)) is not None:
            return verb
        return cls.of(_read_once(row), refine=refine)

    @classmethod
    def applied(cls, row: DeferredQuestion) -> "Verb | None":
        """The option an answer was applied as: a model's reading when one was needed, else the words' own."""
        return cls.of(str(row.evidence.get(READ_KEY) or row.answer_text))

    @classmethod
    def shown(cls, row: DeferredQuestion) -> tuple[CardOption, ...]:
        """The card's own options, and any option it predates."""
        recorded = CardOption.parse_all(row.options_json)
        labels = {option.label for option in recorded}
        return (*recorded, *(option for option in cls.options() if option.label not in labels))

    @classmethod
    def answered_yes(cls, row: DeferredQuestion) -> bool:
        """Whether *row* is a ticket's start card whose recorded answer starts the ticket."""
        return row.dedupe_marker.startswith(START_TICKET_CARD) and cls.applied(row) is cls.YES

    @classmethod
    def options(cls, *, stale: bool = False, first: "Verb | None" = None) -> tuple[CardOption, ...]:
        lead = first or (cls.NEVER if stale else cls.YES)
        return tuple(
            CardOption(verb, description, recommended=verb == lead)
            for verb, description in sorted(_DESCRIPTIONS.items(), key=lambda item: item[0] != lead)
        )

    @classmethod
    def advised(cls, recommendation: Recommendation | None) -> "Verb":
        """The option a check's advice marks: start is yes, close as done is never, anything else is not now."""
        if recommendation is None or recommendation is Recommendation.START:
            return cls.YES
        return cls.NEVER if recommendation is Recommendation.CLOSE_AS_DONE else cls.NOT_NOW


_SPELLED_ALONE = {
    **{verb.value: verb for verb in Verb},
    "yes": Verb.YES,
    "start": Verb.YES,
    "go": Verb.YES,
    "later": Verb.NOT_NOW,
    "no": Verb.NEVER,
    "close": Verb.NEVER,
}


def _read_once(row: DeferredQuestion) -> str:
    """The reading kept on the card, by this copy of it or another; a model is asked only when none is kept yet."""
    kept = DeferredQuestion.objects.values_list("evidence", flat=True).get(pk=row.pk)
    if READ_KEY not in kept:
        reading = _model_reading(row)
        with transaction.atomic():
            locked = DeferredQuestion.objects.select_for_update().get(pk=row.pk)
            if READ_KEY not in locked.evidence:
                locked.evidence |= {READ_KEY: reading}
                locked.save(update_fields=["evidence"])
        kept = locked.evidence
    row.evidence = kept
    return str(kept[READ_KEY])


def _model_reading(row: DeferredQuestion) -> str:
    """The label a model reads the answer as, "" when it reads none or no model can be had; a failed turn raises."""
    try:
        picked = get_resolver(CARD_OPTION_READING)(row.answer_text, row, Verb.shown(row))
    except (KeyError, CredentialError):
        logger.warning("No model can read the answer to start card %s", row.pk, exc_info=True)
        return ""
    return picked.label if isinstance(picked, CardOption) else ""


def read_again_next_pass(applier: Callable[[DeferredQuestion], bool]) -> Callable[[DeferredQuestion], bool]:
    """An answer whose model turn failed stays unapplied, with no failure noted, for the next pass to read again."""

    @functools.wraps(applier)
    def apply(row: DeferredQuestion) -> bool:
        try:
            return applier(row)
        except UnreportedError as later:
            logger.info("The answer to start card %s is read again on the next pass: %s", row.pk, later)
            return False

    return apply


def order_moves(row: DeferredQuestion) -> str:
    """What a coordinator may do with an admin's words on a start card that pick no option; empty on any other card."""
    evidence = row.evidence if isinstance(row.evidence, dict) else {}
    if not row.dedupe_marker.startswith(START_TICKET_CARD) or (ticket := evidence.get(TICKET_KEY)) is None:
        return ""
    return (
        f"Carry out what the words decide, as that admin: `ticket_transition {ticket} put_on_hold`, with a reason in "
        f"your own words, sets ticket {ticket} aside, `ticket_transition {ticket} ignore` drops it and `ticket_start` "
        "with its issue link starts it. When the words decide nothing, ask the admin."
    )

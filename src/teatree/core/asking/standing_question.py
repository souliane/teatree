"""The one question both doors ask before anything is done: are these words for always or just this once.

A chat message read as a standing rule and the session's ``directive capture`` record the words and ask this card at
once. Their answer on an owner channel is the yes ``Directive.admit`` needs, so no question follows the interpretation.
"""

from dataclasses import replace
from enum import StrEnum

from django.db import transaction

from teatree.core.answering.directive_words import with_directive_words
from teatree.core.answering.escalation import reach_coordinator
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.modelkit.question_card import CardOption, QuestionCard
from teatree.core.models import DeferredQuestion, Directive, IncomingEvent, Task
from teatree.core.models.approval_dial import auto_answer_by_policy, policy_dial
from teatree.core.models.approval_policy import DIRECTIVE_ADMIT, Decision, approval_policy
from teatree.core.models.provenance import Provenance
from teatree.core.models.ratification import RatificationVerdict, classify_ratification_answer
from teatree.slack_mrkdwn import without_pings

ALWAYS_AND_NOW = CardOption("Always, and to the current work", "I record it as a standing rule and apply it now too.")
ALWAYS = CardOption("Always, for new work", "I record it as a standing rule for the work that starts after it.")
ONCE = CardOption("Just this once", "I apply it to the current work now and record no rule.")
NO = CardOption("No", "I do nothing with these words.")
_QUESTION = "Is this a standing rule for the factory, or just for this once?"
_ASKED = "Nothing is interpreted, recorded as a rule or done before you answer."
UNDECIDABLE = "Your last answer was not one of the choices, so nothing is done yet."
NOT_FROM_THE_OWNER = "The last answer did not come from you, so nothing is done yet."
CLOSED_UNANSWERED = "The last question was closed before you answered, so nothing is done yet."


class Choice(StrEnum):
    ALWAYS = "always"
    ALWAYS_AND_NOW = "always_and_now"
    ONCE = "once"
    REFUSED = "refused"
    UNDECIDED = "undecided"


_BY_VERDICT = {
    RatificationVerdict.APPROVAL: Choice.ALWAYS,
    RatificationVerdict.ONCE: Choice.ONCE,
    RatificationVerdict.DENIAL: Choice.REFUSED,
    RatificationVerdict.UNRECOGNISED: Choice.UNDECIDED,
}


def capture_and_ask(
    words: str, *, source: str, scope: str = "", event: IncomingEvent | None = None, conversation: int | None = None
) -> Directive:
    """Record *words* and ask the one question; *conversation* is the coordinator task they were said to."""
    with transaction.atomic():
        directive = Directive.objects.capture(words, source=source, scope_overlay=scope, source_event=event)
        if conversation is not None:
            directive.extra = {"coordinator_task": conversation}
            directive.save(update_fields=["extra"])
        ask_always_or_once(directive)
    return directive


def ask_always_or_once(directive: Directive, *, why: str = _ASKED) -> DeferredQuestion:
    """Ask the card and bind it; the owner's graduated policy answers it for them, audited."""
    asked = directive.ratify_question
    marker = f"directive_ratify:{directive.pk}:{directive.generation}{':reask' if asked is not None else ''}"
    question = DeferredQuestion.record(_QUESTION, options_hash=marker, card=_card(directive, why=why))
    directive.ask_standing(question)
    if approval_policy(DIRECTIVE_ADMIT, directive.taint, dial=policy_dial) is Decision.AUTO_APPROVE:
        auto_answer_by_policy(question, ALWAYS.label)
    return question


def read_choice(question: DeferredQuestion) -> Choice:
    """A tapped choice by its label, any other answer through the one ratification classifier."""
    answer = question.answer_text.strip()
    by_label = {
        ALWAYS_AND_NOW.label: Choice.ALWAYS_AND_NOW,
        ALWAYS.label: Choice.ALWAYS,
        ONCE.label: Choice.ONCE,
        NO.label: Choice.REFUSED,
    }
    return by_label.get(answer) or _BY_VERDICT[classify_ratification_answer(answer)]


def apply_now(directive: Directive) -> None:
    """Hand the owner's words, once, to the coordinator who heard them; a session that captured them applies its own."""
    if directive.source == Directive.Source.CLI or directive.extra.get("applied_now"):
        return
    said_to = Task.objects.filter(pk=directive.extra.get("coordinator_task")).first()
    reach_coordinator(
        said_to.ticket.overlay if said_to is not None else directive.scope_overlay,
        ticket_id=said_to.ticket_id if said_to is not None else None,
        event_id=f"standing-now:{directive.pk}",
        message=(
            f"The owner answered that their words of directive #{directive.pk} apply to the current work now: "
            f"{directive.raw_text}\nApply them to the work in flight once, and tell them in one line what you changed."
        ),
    )
    directive.extra = {**directive.extra, "applied_now": True}
    directive.save(update_fields=["extra"])


def _card(directive: Directive, *, why: str) -> QuestionCard:
    """Words from a message that the card can neither quote nor link are never offered as a standing rule."""
    trusted = directive.taint == Provenance.OWNER
    card = QuestionCard(
        decision=AdminDecision.ARCHITECTURE,
        checked=(f"The words come from {'you' if trusted else 'an incoming message'}.",),
        blocker="Only the owner decides whether words change how the factory works for good.",
        why=why,
        options=_options(trusted=trusted, shown=True),
        subject=directive.card_subject,
        about=directive.card_about,
    )
    if card.only_too_long(_QUESTION):
        card = replace(card, about=directive.card_about_by_date)
    card, shown = _with_words(card, directive, trusted=trusted)
    return card if shown else replace(card, options=_options(trusted=trusted, shown=False))


def _with_words(card: QuestionCard, directive: Directive, *, trusted: bool) -> tuple[QuestionCard, bool]:
    event = directive.source_event
    if not trusted and event is not None:
        quoted = card.with_quote(_QUESTION, without_pings(event.body.strip()))
        if quoted.quoted:
            return quoted, True
    words = directive.raw_text if trusted else without_pings(directive.raw_text)
    return with_directive_words(card, _QUESTION, words, directive)


def _options(*, trusted: bool, shown: bool) -> tuple[CardOption, ...]:
    if trusted:
        return replace(ALWAYS, recommended=True), ALWAYS_AND_NOW, ONCE
    if shown:
        return replace(ONCE, recommended=True), ALWAYS, ALWAYS_AND_NOW
    return replace(ONCE, recommended=True), NO

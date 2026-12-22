"""How an owner's reply to a started-ticket card is read: the option it picks, or none at all."""

from teatree.core.models.deferred_question import DeferredQuestion
from teatree.started_tickets import asks
from teatree.utils.negation import clauses, negation_start

# Ignoring retires the ticket, so only a reply that leads with it picks it.
_NAMEABLE = {answer.value: answer for answer in asks.Answer if answer is not asks.Answer.IGNORE}


def named_answer(question: DeferredQuestion) -> asks.Answer | None:
    """The option an owner's reply picks, or ``None`` when it picks none and is an instruction to the coordinator.

    A reply that leads with an option, or names exactly one non-destructive option, picks it. Free text that names
    none picks the owner's newest option answer to an earlier card of the same ticket and kind: "please read my earlier
    answer" repeats that answer. It is never read as one of the card's options by default.
    """
    if (answer := stated_answer(question.answer_text)) is not None:
        return answer
    named, negated = _named_and_negated(question.answer_text)
    return None if named or negated else earlier_answer(question)


def stated_answer(text: str) -> asks.Answer | None:
    """The option *text* picks by itself: it leads with one, or names exactly one, neither ignore nor negated."""
    if (answer := asks.read_answer(text)) is not None:
        return answer
    named, _ = _named_and_negated(text)
    return named.pop() if len(named) == 1 else None


def _named_and_negated(text: str) -> tuple[set[asks.Answer], set[asks.Answer]]:
    """The options *text* names, and those it names after a negation in the same clause ("do not investigate")."""
    named: set[asks.Answer] = set()
    negated: set[asks.Answer] = set()
    for words in clauses(text):
        negation_at = negation_start(words)
        for index, word in enumerate(words):
            if (answer := _NAMEABLE.get(word)) is not None:
                (negated if index > negation_at else named).add(answer)
    return named, negated


def earlier_answer(question: DeferredQuestion) -> asks.Answer | None:
    """The owner's newest option answer, within the earlier-answer window, to an earlier card like *question*."""
    if (ask := asks.parse_ask(question)) is None:
        return None
    earlier = (
        DeferredQuestion.objects.filter(
            dedupe_marker__startswith=f"{asks.ASK_PREFIX}{ask.ticket_pk}:{ask.kind}:",
            pk__lt=question.pk,
            answered_at__isnull=False,
            resolved_via__in=DeferredQuestion.OWNER_CHANNELS,
            created_at__gte=question.created_at - asks.EARLIER_ANSWER_WINDOW,
        )
        .order_by("-pk")
        .values_list("answer_text", flat=True)
    )
    return next((answer for text in earlier if (answer := asks.read_answer(text)) is not None), None)


def as_picked(answer: asks.Answer, text: str) -> str:
    """*text* led by the option *answer* when it does not lead with it already, so the ladder applies that option."""
    return text if asks.read_answer(text) is answer else f"{answer.value}: {text.strip()}"

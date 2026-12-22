"""Act on the owner's always-or-once answer: interpret and admit, apply once now, reject, or ask again.

The question is asked when the words are captured, so nothing is interpreted or done before their answer, and no
question follows the interpretation. A question they dismissed or the age ceiling retired unanswered rejects; one any
other sweep closed decided nothing, so it is asked again.
"""

from teatree.core.asking.standing_question import (
    CLOSED_UNANSWERED,
    NOT_FROM_THE_OWNER,
    UNDECIDABLE,
    Choice,
    apply_now,
    ask_always_or_once,
    read_choice,
)
from teatree.core.models import DeferredQuestion, Directive

ALWAYS = "always"


def act_on_answer(directive: Directive) -> str:
    """One step on *directive*'s answer; ``ALWAYS`` tells a captured row it may be interpreted now."""
    question = directive.ratify_question
    if question is None:
        ask_always_or_once(directive)
        return "asked"
    if question.answered_at is None:
        return "pending" if question.dismissed_at is None else _closed_unanswered(directive, question)
    choice = read_choice(question) if question.answered_on_owner_channel else None
    if choice is None or choice is Choice.UNDECIDED:
        ask_always_or_once(directive, why=UNDECIDABLE if choice else NOT_FROM_THE_OWNER)
        return "reasked"
    return _on_choice(directive, choice, question)


def _on_choice(directive: Directive, choice: Choice, question: DeferredQuestion) -> str:
    if choice is Choice.REFUSED:
        directive.reject(f"declined: {question.answer_text.strip()!r}")
        return "rejected"
    if choice in {Choice.ONCE, Choice.ALWAYS_AND_NOW}:
        apply_now(directive)
    if choice is Choice.ONCE:
        directive.reject("just this once: applied to the current work, no rule recorded")
        return "applied_once"
    if directive.state in {Directive.State.INTERPRETED, Directive.State.RATIFY_PENDING}:
        directive.admit()
        return "admitted"
    return ALWAYS


def _closed_unanswered(directive: Directive, question: DeferredQuestion) -> str:
    owner_dismissed = question.resolved_via != DeferredQuestion.ResolvedVia.STALE
    if owner_dismissed or DeferredQuestion.objects.filter(pk=question.pk).retired_by_age_ceiling().exists():
        directive.reject(f"not answered: {question.dismissed_reason}")
        return "rejected"
    ask_always_or_once(directive, why=CLOSED_UNANSWERED)
    return "reasked"

"""What binding a Slack reply to a card comes to: the answer to apply, or why no single card takes it."""

from dataclasses import dataclass, field
from enum import StrEnum

from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.operator_identity import current_identity


class TypedIn(StrEnum):
    """Where the words of an answer were typed: a chat message, the dashboard inbox form, or a tool or command."""

    CHAT = "chat"
    INBOX_FORM = "inbox_form"
    TOOL = "tool"


@dataclass(frozen=True, slots=True)
class BoundAnswer:
    """A reply matched to the question it answers, with the text to apply."""

    question: DeferredQuestion
    answer: str
    answered_by: str = ""
    from_click: bool = False
    via: str = DeferredQuestion.ResolvedVia.SLACK
    #: Read from a message outside the card's thread: applying it says in one line which card it answered.
    outside_the_thread: bool = False
    direct_option: bool = False
    typed_in: TypedIn = field(kw_only=True)

    @property
    def verified_person(self) -> str:
        return f"slack:{self.answered_by}" if self.via == DeferredQuestion.ResolvedVia.SLACK else current_identity()


@dataclass(frozen=True, slots=True)
class AmbiguousCards:
    question_ids: tuple[int, ...]


def taken_as_answer_line(bound: BoundAnswer) -> str:
    """The one line that says which card a message outside its thread answered, so a wrong binding shows at once."""
    return (
        f'Took your message as the answer to the card "{bound.question.question}": {bound.answer}. '
        "Say so here if it was not meant for that card."
    )


class CardThreadStop(StrEnum):
    CLOSED = "no pending card in this thread"
    NOT_WAITING = "the named question is not waiting"
    OPTIONS_ONLY = "the reply does not match a card option"
    WITHDRAWN = "the card was withdrawn without an answer"


CLOSED_CARD_STOPS = frozenset({CardThreadStop.CLOSED, CardThreadStop.NOT_WAITING, CardThreadStop.WITHDRAWN})
"""The stops of a card that no longer waits: the admin's words there still reach the work, never a refusal."""


@dataclass(frozen=True, slots=True)
class UnmatchedCardThread:
    reason: CardThreadStop
    question_id: int | None = None
    options: tuple[str, ...] = ()

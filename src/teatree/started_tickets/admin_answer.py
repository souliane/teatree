"""Whether an admin's answer frees a held ticket: the one predicate every release of a wait or a park reads."""

from teatree.core.modelkit.answer_text import STOP_LABELS, option_label
from teatree.core.modelkit.card_option import CardOption, Recommendation
from teatree.core.models import Ticket
from teatree.core.models.blocked_step import MARKER_PREFIX, RECOVERY_MARKER_PREFIX
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.question_text import live_options
from teatree.started_tickets.asks import ASK_PREFIX, Answer

#: Cards whose options the factory wrote itself, so it knows which of them keep the ticket stopped.
_FACTORY_WRITTEN = (MARKER_PREFIX, RECOVERY_MARKER_PREFIX, ASK_PREFIX)
#: The tickets an answer was already applied to, kept on the answered card.
APPLIED_TO = "started_ticket_answer_applied_to"


def _words(text: str) -> str:
    return " ".join(text.casefold().split())


_KEEPS_IT_STOPPED = frozenset(_words(label) for label in (*STOP_LABELS, Answer.IGNORE.shown_label))


def affirmative(row: DeferredQuestion) -> bool:
    """The admin named or delegated an option of this card that moves the work on.

    On a card the factory wrote, any option but its stops moves the work on; on an agent's card only its
    recommended option does, since the factory cannot read which of an agent's options keep the ticket stopped.
    """
    if not row.answered_by_an_admin:
        return False
    chosen = chosen_option(row)
    if chosen is None:
        return False
    if row.dedupe_marker.startswith(_FACTORY_WRITTEN):
        return _words(chosen.label) not in _KEEPS_IT_STOPPED
    return Recommendation.of(row.options_json).picks(chosen)


def chosen_option(row: DeferredQuestion) -> CardOption | None:
    """Read an option named by the answer, or the recommendation when the answer delegates the choice."""
    answer = _words(option_label(row.answer_text))
    options = CardOption.parse_all(row.options_json)
    if exact := next((option for option in options if _words(option.label) == answer), None):
        return exact
    leading = [option for option in options if answer and _words(option.label).startswith(f"{answer} ")]
    if len(leading) == 1:
        return leading[0]
    if CardOption.is_delegation(row.answer_text):
        vouched = live_options(row.options_json, row.options_hash)
        return CardOption.recommendation(CardOption.from_options(vouched or ())).choice
    return None


def applied_to(question: DeferredQuestion) -> set[int]:
    raw = question.evidence.get(APPLIED_TO, []) if isinstance(question.evidence, dict) else []
    return {pk for pk in raw if isinstance(pk, int)} if isinstance(raw, list) else set()


def followed_by_a_task(ticket: Ticket, question: DeferredQuestion) -> bool:
    return ticket.tasks.filter(created_at__gt=question.answered_at).exists()

"""An owner answer typed in the owner's own session closes the card and resumes the parked task."""

from collections.abc import Callable, Sequence
from dataclasses import dataclass

from teatree.core import notify
from teatree.core.answering.card_authority import answer_provenance, asks_a_person, card_answer_refusal
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.question_text import option_labels
from teatree.core.notify_targets import resolve_user_id
from teatree.core.session_identity import current_session_id
from teatree.loop.question_binding import BoundAnswer, apply_bound_answer
from teatree.loop.question_binding_outcomes import TypedIn


@dataclass(frozen=True, slots=True)
class OwnerAnswerOutcome:
    answered: tuple[int, ...]
    already_answered: tuple[int, ...]
    refused: tuple[int, ...]


OWNER_WORDS_KEY = "owner_words"


def answer_cards_as_owner(
    question_ids: Sequence[int],
    text: str,
    *,
    owner_words: str = "",
    answered_by: str = "",
) -> OwnerAnswerOutcome:
    """Answer each pending card the owner was shown through the Slack answer seam; an action card only its button.

    A card the factory kept internal (never posted, or withheld) is answered too: the owner's typed words close it and
    resume its parked task, wherever they saw the question.

    *owner_words* is what the owner actually said when *text* is the button label it maps to: it is kept on the
    answered card, so the label a gate needs never replaces their own words. *answered_by* names a signed-in person
    over the network; the owner's own session answers as its session id. A session's words come through a command,
    so they settle the card and record no standing permission.
    """
    answerer = answered_by or current_session_id()
    return _settle(
        question_ids,
        lambda row: BoundAnswer(
            question=row,
            answer=text,
            answered_by=answerer,
            via=DeferredQuestion.ResolvedVia.OPERATOR,
            typed_in=TypedIn.TOOL,
        ),
        owner_words=owner_words,
    )


def _settle(
    question_ids: Sequence[int], bound_for: Callable[[DeferredQuestion], BoundAnswer], *, owner_words: str = ""
) -> OwnerAnswerOutcome:
    backend = notify.resolve_owner_dm_backend()[0]
    answered: list[int] = []
    already: list[int] = []
    refused: list[int] = []
    for pk in question_ids:
        row = DeferredQuestion.objects.filter(pk=pk).first()
        if row is None:
            refused.append(pk)
        elif not row.is_pending:
            already.append(pk)
        elif apply_bound_answer(bound_for(row), backend=backend):
            answered.append(pk)
            keep_owner_words(pk, owner_words)
        else:
            refused.append(pk)
    return OwnerAnswerOutcome(tuple(answered), tuple(already), tuple(refused))


def keep_owner_words(pk: int, owner_words: str) -> None:
    if not owner_words.strip():
        return
    row = DeferredQuestion.objects.get(pk=pk)
    evidence = row.evidence if isinstance(row.evidence, dict) else {}
    row.evidence = {**evidence, OWNER_WORDS_KEY: owner_words.strip()}
    row.save(update_fields=["evidence"])


def _card_a_person_may_answer(question_id: int, person: str, *, admin: bool) -> DeferredQuestion | None:
    row = DeferredQuestion.objects.filter(pk=question_id).first()
    refused = (
        row is None
        or not asks_a_person(row)
        or card_answer_refusal(row, person, admin=admin, owner_id=resolve_user_id())
    )
    return None if refused else row


def _refused(question_id: int) -> OwnerAnswerOutcome:
    return OwnerAnswerOutcome(answered=(), already_answered=(), refused=(question_id,))


def answer_card_as_person(
    question_id: int, text: str, *, person: str, admin: bool, typed_in: TypedIn
) -> OwnerAnswerOutcome:
    """A signed-in person's answer to an owner card they may answer, from any surface; any other card is refused."""
    if _card_a_person_may_answer(question_id, person, admin=admin) is None:
        return _refused(question_id)
    via = answer_provenance(DeferredQuestion.ResolvedVia.OPERATOR, admin=admin)
    return _settle(
        [question_id],
        lambda row: BoundAnswer(question=row, answer=text, answered_by=person, via=via, typed_in=typed_in),
    )


def choose_card_option_as_person(
    question_id: int, label: str, *, person: str, admin: bool, typed_in: TypedIn
) -> OwnerAnswerOutcome:
    """A signed-in person's own choice of one of a card's options, as a chat button tap is; any other is refused."""
    row = _card_a_person_may_answer(question_id, person, admin=admin)
    if row is None or label not in option_labels(row.options_json):
        return _refused(question_id)
    via = answer_provenance(DeferredQuestion.ResolvedVia.OPERATOR, admin=admin)
    return _settle(
        [question_id],
        lambda card: BoundAnswer(
            question=card, answer=label, answered_by=person, via=via, from_click=True, typed_in=typed_in
        ),
    )

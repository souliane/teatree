"""A card's exhibit: the exact text the owner is asked about, shown beside the card and outside its word limits."""

import dataclasses

from teatree.core.modelkit.question_card import MAX_EXHIBIT_CHARS, QuestionCard, plain_text
from tests._owner_channel import OWNER_CARD

QUESTION = "Post this update?"
PARAGRAPH = "A sentence of plain words that fills a whole line of the exhibit for the owner to read.\n\n"


def test_a_long_multi_line_exhibit_leaves_the_card_valid() -> None:
    card = dataclasses.replace(OWNER_CARD, exhibit=PARAGRAPH * 30)

    assert card.problems(QUESTION) == []


def test_an_exhibit_over_the_cap_is_a_problem() -> None:
    card = dataclasses.replace(OWNER_CARD, exhibit="x" * (MAX_EXHIBIT_CHARS + 1))

    assert [problem for problem in card.problems(QUESTION) if "exhibit" in problem]


def test_the_exhibit_is_not_part_of_the_shown_card() -> None:
    card = dataclasses.replace(OWNER_CARD, exhibit="the exact words of the post")

    assert "exact words" not in plain_text(card.view(QUESTION, ref=1))


def test_the_exhibit_round_trips_through_the_stored_evidence() -> None:
    card = dataclasses.replace(OWNER_CARD, exhibit=PARAGRAPH * 3)

    assert QuestionCard.from_row(card.to_evidence(), card.options_json()) == card

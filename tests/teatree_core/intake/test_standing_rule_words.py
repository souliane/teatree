"""Only a leading ``factory:`` or words saying they should become a standing rule ask for a standing rule."""

import pytest

from teatree.core.intake.standing_rule_words import asks_for_a_standing_rule

CARD_RELAY = (
    "Admin slack:U0AS2DF6GHJ replied in the Slack thread of card 295, which asked: Move to PostgreSQL?\n"
    "Subject: the database.\nHis order: do it now\n"
    "It picks none of the card's options, so the card is settled with these words and nothing else was applied. "
    "Carry out the order as that admin, and answer them in your own words; your answer is posted in this thread.\n"
)


@pytest.mark.parametrize(
    "words",
    [
        "factory: never merge on Fridays",
        "  Factory : post the digest at nine",
        "this should become a standing rule: ask before posting",
        "keep it as a standing factory rule",
    ],
)
def test_marked_words_ask_for_a_standing_rule(words: str) -> None:
    assert asks_for_a_standing_rule(words)


@pytest.mark.parametrize(
    "words",
    [
        CARD_RELAY,
        "remove the autonomy setting now",
        "from now on never merge on Fridays",
        "no, fix this instead please. no question needed here",
        "this was a one off for now, not a factory: rule",
    ],
)
def test_a_card_reply_relay_or_a_one_off_order_asks_for_none(words: str) -> None:
    assert not asks_for_a_standing_rule(words)

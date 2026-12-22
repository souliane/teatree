import dataclasses

from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.modelkit.plain_sentence import fitted_card, identifiers_as_words, in_pieces, one_sentence, shortened
from teatree.core.modelkit.question_card import MAX_SENTENCE_CHARS, QuestionCard

LINK = "https://gitlab.example.com/group/repo/-/issues/7"
LONG = (
    "The worker restarted while the review was running and the lease expired before the reviewer could record "
    "its verdict, so the ticket went back to the queue and a second reviewer started from the same head. "
    "Nothing was lost, but the second run cost another hour."
)


def test_one_sentence_keeps_every_word_of_a_long_text() -> None:
    text = " ".join(f"word{n}" for n in range(120)).replace("word", "step ")

    assert one_sentence(text).rstrip(".").split() == text.split()


def test_with_nothing_to_click_the_text_is_shown_whole() -> None:
    assert shortened(LONG, 80, whole_at="") == " ".join(LONG.split())


def test_with_a_link_a_long_text_ends_at_its_last_whole_sentence_that_fits() -> None:
    shown = shortened(LONG, 220, whole_at=LINK)

    assert shown == f"{LONG.split('. ', maxsplit=1)[0]}.…"
    assert len(shown) <= 220


def test_with_a_link_a_first_sentence_over_the_limit_ends_at_a_word_and_an_ellipsis() -> None:
    shown = shortened(LONG, 60, whole_at=LINK)

    assert shown == "The worker restarted while the review was running and the…"
    assert len(shown) <= 60


def test_pieces_stay_under_the_limit_and_lose_nothing() -> None:
    text = " ".join([LONG] * 40)

    pieces = in_pieces(text, 500)

    assert all(len(piece) <= 500 for piece in pieces)
    assert " ".join(pieces).split() == text.split()
    assert all(piece.endswith(".") for piece in pieces)


def test_a_word_longer_than_the_limit_is_the_one_place_a_piece_breaks_inside_a_word() -> None:
    url = "https://example.com/" + "a" * 50

    assert in_pieces(f"see {url}", 30) == ["see", url[:30], url[30:60], url[60:]]


def test_code_names_read_as_words_and_a_link_stays_as_it_is() -> None:
    assert identifiers_as_words("Send the store_id to the supplier") == "Send the store id to the supplier"
    assert (
        identifiers_as_words("Fix the crash at https://example.com/api/orders/ page")
        == "Fix the crash at https://example.com/api/orders/ page"
    )


def test_every_long_sentence_is_kept_whole_beside_a_complete_reference() -> None:
    long = "The suite declares " + ", ".join(["another customer"] * 20) + "."
    card = QuestionCard(
        decision=AdminDecision.ARCHITECTURE,
        checked=(long, "The ticket was read."),
        blocker=long,
        why=long,
        if_unanswered=long,
    )
    question = "Which customer is tested?"

    fitted = fitted_card(card)

    assert any("at most" in problem for problem in card.problems(question))
    assert fitted.problems(question) == []
    for sentence in (fitted.checked[0], fitted.blocker, fitted.why, fitted.if_unanswered):
        assert len(sentence) <= MAX_SENTENCE_CHARS
        assert sentence.endswith(".")
    assert fitted.checked[1] == "The ticket was read."
    assert fitted.exhibit.split("\n\n") == [long] * 4
    existing = fitted_card(dataclasses.replace(card, exhibit="The proposed text.")).exhibit
    assert existing.split("\n\n") == ["The proposed text.", *([long] * 4)]


def test_a_card_whose_sentences_read_within_the_cap_is_left_as_it_is() -> None:
    card = QuestionCard(
        decision=AdminDecision.ARCHITECTURE,
        checked=(f"I read <https://code.acme.test/{'a' * 300}|the change>.",),
        blocker="The merge waits.",
        why="The owner decides.",
    )

    assert fitted_card(card) is card

from tests._doc_corpus import charter_text


def test_checkout_custody_has_one_architectural_explanation() -> None:
    text = charter_text()
    assert text.count("**One agent per checkout.**") == 1

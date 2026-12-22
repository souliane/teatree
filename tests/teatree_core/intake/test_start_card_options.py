"""Which typed replies read as a start card option by their own words; every other reply is the model's to read."""

import pytest

from teatree.core.intake.start_card_options import Verb


@pytest.mark.parametrize(
    ("text", "verb"),
    [
        pytest.param("yes", Verb.YES, id="yes"),
        pytest.param("Yes, start.", Verb.YES, id="yes-start-label"),
        pytest.param("start", Verb.YES, id="start"),
        pytest.param("go", Verb.YES, id="go"),
        pytest.param("not now", Verb.NOT_NOW, id="not-now"),
        pytest.param("later", Verb.NOT_NOW, id="later"),
        pytest.param("never", Verb.NEVER, id="never"),
        pytest.param("no", Verb.NEVER, id="no"),
        pytest.param("close", Verb.NEVER, id="close"),
        pytest.param("Never.", Verb.NEVER, id="never-with-punctuation"),
        pytest.param("on hold", Verb.ON_HOLD, id="on-hold"),
        pytest.param("On hold.", Verb.ON_HOLD, id="on-hold-with-punctuation"),
        pytest.param("Start it please", None, id="start-with-words-goes-to-the-model"),
        pytest.param("later, busy", None, id="later-with-words-goes-to-the-model"),
        pytest.param("no, not now", None, id="no-not-now-goes-to-the-model"),
        pytest.param("no 2", None, id="no-with-a-number-is-not-never"),
        pytest.param("close #12", None, id="close-with-a-reference-is-not-never"),
        pytest.param("close it", None, id="close-with-more-words-is-not-never"),
        pytest.param("no rush, go ahead", None, id="no-rush"),
        pytest.param("refine", None, id="refine-not-offered"),
        pytest.param("On hold until the customer answers", None, id="on-hold-with-words-goes-to-the-model"),
        pytest.param("hold on, I need to ask the customer first", None, id="hold-on-is-not-on-hold"),
        pytest.param("perhaps", None, id="unclear"),
    ],
)
def test_only_a_bare_label_or_a_single_word_reads_without_a_model(text: str, verb: Verb | None) -> None:
    assert Verb.of(text) is verb


@pytest.mark.parametrize("lead", ["yes", "start", "go", "later", "no", "close", *Verb])
def test_a_reply_that_says_more_than_an_option_is_never_read_by_its_first_words(lead: str) -> None:
    assert Verb.of(f"{lead}, but only after the customer confirms in January", refine=True) is None

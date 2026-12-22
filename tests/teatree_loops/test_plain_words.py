from teatree.loops.plain_words import LOOP_WORDS, loop_sentence, loop_title, preset_title
from teatree.loops.registry import iter_loops


def test_every_registered_loop_has_a_title_and_one_short_sentence() -> None:
    assert sorted(LOOP_WORDS) == sorted(loop.name for loop in iter_loops())
    assert all(len(sentence) <= 100 and sentence.count(".") == 1 for _title, sentence in LOOP_WORDS.values())


def test_what_somebody_added_reads_as_its_name_and_its_own_first_sentence() -> None:
    assert loop_title("price_watch") == "Price watch"
    assert loop_sentence("price_watch", "Compares prices. Runs in the shop.") == "Compares prices"
    assert preset_title("quiet-week") == "Quiet week"

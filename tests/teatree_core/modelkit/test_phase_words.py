from teatree.core.modelkit.phase_words import PHASE_WORDS, phase_words
from teatree.core.modelkit.phases import KNOWN_PHASES


def test_every_phase_an_agent_runs_in_has_words_a_person_reads() -> None:
    assert sorted(PHASE_WORDS) == sorted(KNOWN_PHASES)
    assert all(words[0].isupper() and "_" not in words for words in PHASE_WORDS.values())


def test_a_phase_nobody_named_reads_as_its_name() -> None:
    assert phase_words("e2e_warm_up") == "E2e warm up"

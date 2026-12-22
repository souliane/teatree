"""Clause-scoped negation of a reply, and why three older readers keep a negation rule of their own."""

from teatree.cli.review.live_approval import _clause_has_phrase
from teatree.core.models.ratification import RatificationVerdict, classify_ratification_answer
from teatree.loops.dream import citation_snap
from teatree.utils.negation import clauses, negates, negation_start


def test_each_clause_reads_its_own_negation() -> None:
    first, second = clauses("Do not investigate, rework it")

    assert (first[negation_start(first) :], second[negation_start(second) :]) == (["not", "investigate"], [])


def test_a_contraction_and_a_curly_apostrophe_negate_too() -> None:
    [words] = clauses("don\u2019t rework")

    assert negation_start(words) == 0
    assert negates("won't")


def test_a_clause_without_a_negator_has_none() -> None:
    [words] = clauses("rework it please")

    assert negation_start(words) == len(words)


def test_a_ratification_no_negates_only_the_word_it_stands_beside() -> None:
    [words] = clauses("NO SETTING RATIFIED")

    assert negation_start(words) == 0
    assert classify_ratification_answer("NO SETTING, RATIFIED") is RatificationVerdict.APPROVAL


def test_a_citation_snap_also_counts_none_and_nor_as_a_polarity_flip() -> None:
    assert {"none", "nor"} <= citation_snap._SNAP_NEGATORS
    assert not negates("none")
    assert not negates("nor")


def test_a_live_approval_refuses_a_clause_with_a_negation_anywhere_in_it() -> None:
    [words] = clauses("ship it not now")

    assert negation_start(words) == 2
    assert not _clause_has_phrase("ship it not now", "ship it")

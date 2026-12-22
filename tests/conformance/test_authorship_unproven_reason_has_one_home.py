"""Why authorship stays unproven is said in one place: ``review_candidate.AUTHORSHIP_UNPROVEN``."""

from tests.conformance._src_tree import spelling_sites

HOME = "teatree/core/review/review_candidate.py"


def test_only_the_authorship_check_spells_why_authorship_is_unproven() -> None:
    assert spelling_sites("authorship could not be proved") == [HOME]

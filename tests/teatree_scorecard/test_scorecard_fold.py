"""The time fold: every moment is in exactly one class, so the buckets add up to the elapsed time."""

import pytest

from teatree.scorecard.classes import SCORED, CauseClass
from teatree.scorecard.fold import Tag, fold
from tests._scorecard_kit import at

F = CauseClass


def _scored(hours: dict[CauseClass, float]) -> float:
    return sum(hours[cause] for cause in SCORED)


class TestTheBucketsAddUpToTheElapsedTime:
    def test_each_kind_of_time_lands_in_its_own_class(self) -> None:
        tags = [
            Tag(at(1), at(3), F.EXTERNAL_OWNER, "owner question"),
            Tag(at(3), at(4), F.OWN_INFRA, "usage window"),
            Tag(at(5), at(8), F.EXTERNAL_REVIEW, "review wait"),
        ]

        hours = fold(at(0), at(10), tags, pr_opened_at=at(5))

        assert hours[F.EXTERNAL_OWNER] == pytest.approx(2.0)
        assert hours[F.OWN_INFRA] == pytest.approx(1.0)
        assert hours[F.EXTERNAL_REVIEW] == pytest.approx(3.0)
        assert hours[F.UNCLASSIFIED] == pytest.approx(2.0)
        assert hours[F.FACTORY] == pytest.approx(2.0)
        assert sum(hours.values()) == pytest.approx(10.0)
        assert _scored(hours) == pytest.approx(3.0)

    def test_an_owner_question_that_overlaps_the_review_wait_is_counted_once_as_the_owners(self) -> None:
        tags = [Tag(at(1), at(4), F.EXTERNAL_OWNER), Tag(at(3), at(6), F.EXTERNAL_REVIEW)]

        hours = fold(at(0), at(10), tags, pr_opened_at=at(3))

        assert hours[F.EXTERNAL_OWNER] == pytest.approx(3.0)
        assert hours[F.EXTERNAL_REVIEW] == pytest.approx(2.0)
        assert sum(hours.values()) == pytest.approx(10.0)

    def test_a_review_wait_is_never_scored_even_when_a_factory_tag_covers_it(self) -> None:
        tags = [Tag(at(2), at(6), F.FACTORY, "task"), Tag(at(4), at(6), F.EXTERNAL_REVIEW)]

        hours = fold(at(0), at(8), tags, pr_opened_at=at(2))

        assert hours[F.EXTERNAL_REVIEW] == pytest.approx(2.0)
        assert hours[F.FACTORY] == pytest.approx(4.0)

    def test_untagged_time_before_the_merge_request_is_the_factorys_and_after_it_is_unclassified(self) -> None:
        hours = fold(at(0), at(10), [], pr_opened_at=at(6))

        assert hours[F.FACTORY] == pytest.approx(6.0)
        assert hours[F.UNCLASSIFIED] == pytest.approx(4.0)

    def test_a_tag_outside_the_window_is_cut_to_it(self) -> None:
        hours = fold(at(2), at(4), [Tag(at(0), at(9), F.EXTERNAL_OWNER)], pr_opened_at=None)

        assert hours[F.EXTERNAL_OWNER] == pytest.approx(2.0)
        assert sum(hours.values()) == pytest.approx(2.0)

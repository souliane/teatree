import pytest

from teatree.approvals.authorizing_verdict import authorizing_verdict_at, passing_verdict_at
from teatree.core.models import ReviewVerdict

pytestmark = pytest.mark.django_db

_SLUG = "example-group/tooling/example-factory"
_HEAD = "a" * 40
_OLDER_HEAD = "b" * 40


def _record(verdict: str, reviewer: str, *, head: str = _HEAD) -> ReviewVerdict:
    return ReviewVerdict.record(pr_id=7, slug=_SLUG, reviewed_sha=head, verdict=verdict, reviewer_identity=reviewer)


def _authorizing(head: str = _HEAD) -> ReviewVerdict | None:
    return authorizing_verdict_at(slug=_SLUG, pr_id=7, head_sha=head)


class TestAuthorizingVerdict:
    def test_a_pass_with_no_hold_at_the_head_authorizes(self) -> None:
        passed = _record("merge_safe", "cold-reviewer-a")

        assert _authorizing() == passed

    def test_the_newest_of_two_passes_is_the_one_a_merge_rests_on(self) -> None:
        _record("merge_safe", "cold-reviewer-a")
        newest = _record("merge_safe", "cold-reviewer-b")

        assert _authorizing() == newest

    def test_a_hold_stands_even_when_a_pass_was_recorded_after_it(self) -> None:
        _record("hold", "cold-reviewer-a")
        _record("merge_safe", "cold-reviewer-b")

        assert _authorizing() is None

    def test_a_pass_recorded_at_another_head_does_not_authorize_this_one(self) -> None:
        _record("merge_safe", "cold-reviewer-a", head=_OLDER_HEAD)

        assert _authorizing() is None
        assert _authorizing(_OLDER_HEAD) is not None

    def test_a_pass_is_found_for_the_carry_even_while_a_hold_stands_beside_it(self) -> None:
        passed = _record("merge_safe", "cold-reviewer-b")
        _record("hold", "cold-reviewer-a")

        assert passing_verdict_at(slug=_SLUG, pr_id=7, head_sha=_HEAD) == passed
        assert _authorizing() is None

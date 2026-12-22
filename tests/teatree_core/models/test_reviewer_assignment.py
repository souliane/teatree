"""A review of a head with a standing hold is assigned an identity no hold's reviewer carries."""

from django.test import TestCase

from teatree.core.models import Finding, ReviewVerdict
from teatree.core.models.reviewer_assignment import assigned_reviewer_identity_at
from teatree.core.models.reviewer_identity import is_independent_reviewer_identity, normalize_reviewer_identity
from teatree.core.models.reviewer_lanes import assigned_reviewer_identity

_SLUG = "souliane/teatree"
_HEAD = "a" * 40
_OTHER_HEAD = "b" * 40
_CODE_FINDING = Finding(severity="major", kind="blocking", summary="the loop never ends", file="src/a.py", line=3)


def _hold(pr_id: int, *, identity: str | None = None, head: str = _HEAD) -> ReviewVerdict:
    return ReviewVerdict.record(
        pr_id=pr_id,
        slug=_SLUG,
        reviewed_sha=head,
        verdict="hold",
        reviewer_identity=identity or assigned_reviewer_identity(pr_id),
        findings=[_CODE_FINDING],
    )


def _assigned(pr_id: int) -> str:
    return assigned_reviewer_identity_at(slug=_SLUG, pr_id=pr_id, head_sha=_HEAD)


class TestTheIdentityAssignedToAReview(TestCase):
    def test_a_head_nobody_held_keeps_the_per_pr_identity(self) -> None:
        assert _assigned(7) == assigned_reviewer_identity(7)

    def test_a_hold_at_another_head_leaves_this_head_on_the_per_pr_identity(self) -> None:
        _hold(7, head=_OTHER_HEAD)

        assert _assigned(7) == assigned_reviewer_identity(7)

    def test_a_standing_code_hold_recorded_under_the_per_pr_identity_gets_a_review_of_another_identity(self) -> None:
        hold = _hold(7)

        assigned = _assigned(7)

        assert assigned == f"{assigned_reviewer_identity(7)}-answered-{hold.pk}"
        assert normalize_reviewer_identity(assigned) != hold.reviewer_identity_normalized
        assert is_independent_reviewer_identity(assigned)

    def test_a_pass_beside_the_unanswered_hold_does_not_return_the_review_to_the_hold_reviewers_identity(self) -> None:
        hold = _hold(7)
        ReviewVerdict.record(
            pr_id=7, slug=_SLUG, reviewed_sha=_HEAD, verdict="merge_safe", reviewer_identity="cold-reviewer-other"
        )

        assert _assigned(7) == f"{assigned_reviewer_identity(7)}-answered-{hold.pk}"

    def test_each_further_hold_moves_the_assignment_to_an_identity_no_hold_carries(self) -> None:
        first = _hold(7)
        second = _hold(7, identity=_assigned(7))

        third = _assigned(7)

        carried = {first.reviewer_identity_normalized, second.reviewer_identity_normalized}
        assert normalize_reviewer_identity(third) not in carried
        assert third == f"{assigned_reviewer_identity(7)}-answered-{second.pk}"
        assert is_independent_reviewer_identity(third)

    def test_two_pull_requests_are_never_assigned_each_others_or_their_holds_identity(self) -> None:
        holds = [_hold(7), _hold(8)]

        assigned = [_assigned(7), _assigned(8)]

        hold_identities = {hold.reviewer_identity_normalized for hold in holds}
        assert len(set(assigned)) == 2
        assert not {normalize_reviewer_identity(identity) for identity in assigned} & hold_identities
        assert all(is_independent_reviewer_identity(identity) for identity in assigned)

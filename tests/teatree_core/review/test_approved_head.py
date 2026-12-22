"""The factory pushes nothing onto a head a colleague approved, unless the owner's order names that merge request."""

from unittest.mock import patch

from django.test import TestCase

from teatree.core.publishing.forge_head import ForgeHeadUnreadableError
from teatree.core.review.approved_head import approved_head_push_refusal, counted_approver_at
from teatree.loop.own_mr_fix_rounds import claim_fix_round

_MR = "https://github.com/example-group/example-product/pull/12"
_HEAD = "c" * 40


class TestAnApprovedHeadTakesNoPush(TestCase):
    def test_a_colleagues_approval_refuses_a_push(self) -> None:
        with patch("teatree.core.review.approved_head.colleague_approved", return_value="colleague"):
            refusal = approved_head_push_refusal(_MR, _HEAD)

        assert refusal.startswith("colleague approved cccccccc")

    def test_an_unapproved_head_takes_a_push(self) -> None:
        with patch("teatree.core.review.approved_head.colleague_approved", return_value=""):
            assert approved_head_push_refusal(_MR, _HEAD) == ""

    def test_an_approval_the_forge_cannot_answer_holds_no_fix_round(self) -> None:
        unread = ForgeHeadUnreadableError("GitHub did not answer")
        with patch("teatree.core.review.approved_head.colleague_approved", side_effect=unread):
            assert approved_head_push_refusal(_MR, _HEAD) == ""

    def test_an_approval_the_forge_cannot_answer_counts_no_approver_for_a_clear(self) -> None:
        unread = ForgeHeadUnreadableError("GitHub did not answer")
        with patch("teatree.core.review.approved_head.colleague_approved", side_effect=unread):
            assert counted_approver_at("colleague", _MR, _HEAD) is False

    def test_the_owners_order_lifts_it(self) -> None:
        with (
            patch("teatree.core.review.approved_head.colleague_approved", return_value="colleague"),
            patch("teatree.core.review.approved_head.owner_order", return_value=object()),
        ):
            assert approved_head_push_refusal(_MR, _HEAD) == ""

    def test_a_red_pipeline_or_conflict_fix_still_claims_its_slot_on_an_approved_head(self) -> None:
        for kind in ("ci_red", "merge_conflict"):
            payload = {"fix_kind": kind, "pr_url": _MR, "head_sha": _HEAD}
            with (
                patch("teatree.core.review.approved_head.colleague_approved", return_value="colleague"),
                patch("teatree.loop.own_mr_fix_rounds.claim_red_mr_fix", return_value=True) as claim,
            ):
                assert claim_fix_round(payload) is True

            claim.assert_called_once()

    def test_a_fix_of_the_factorys_own_finding_is_not_claimed_on_an_approved_head(self) -> None:
        payload = {"fix_kind": "review_findings", "head_finding": True, "pr_url": _MR, "head_sha": _HEAD}
        with (
            patch("teatree.core.review.approved_head.colleague_approved", return_value="colleague"),
            patch("teatree.loop.own_mr_fix_rounds.claim_red_mr_fix") as claim,
        ):
            assert claim_fix_round(payload) is False

        claim.assert_not_called()

    def test_a_fix_of_the_review_threads_a_colleague_opened_still_claims_its_slot(self) -> None:
        payload = {"fix_kind": "review_findings", "pr_url": _MR, "head_sha": _HEAD}
        with (
            patch("teatree.core.review.approved_head.colleague_approved", return_value="colleague"),
            patch("teatree.loop.own_mr_fix_rounds.claim_red_mr_fix", return_value=True) as claim,
        ):
            assert claim_fix_round(payload) is True

        claim.assert_called_once()

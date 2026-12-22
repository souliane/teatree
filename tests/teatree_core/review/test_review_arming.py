"""The one arm of a review on a merge request classes the review of our own merge request as ours."""

from django.test import TestCase

from teatree.core.modelkit.review_origin import classed_as_colleague_request, classed_to_start_without_author
from teatree.core.models import Ticket
from teatree.core.models.ticket_start_record import start_refusal
from teatree.core.review.review_arming import ReviewArm, arm_review
from tests._send_gate import allow_forge_repos

SLUG = "acme/backend"
PR_URL = f"https://gitlab.com/{SLUG}/-/merge_requests/7"
HEAD = "a" * 40


class TestArmReview(TestCase):
    def setUp(self) -> None:
        allow_forge_repos(SLUG)

    def test_the_review_of_our_own_merge_request_is_classed_ours_and_starts_with_no_card(self) -> None:
        dispatch = arm_review(ReviewArm(SLUG, 7, HEAD, PR_URL, "test"))

        assert dispatch is not None
        reviewer = Ticket.objects.get(pk=dispatch.task.ticket_id)
        assert classed_to_start_without_author(reviewer.extra)
        assert not classed_as_colleague_request(reviewer.extra)
        assert start_refusal(reviewer, phase="reviewing") is None

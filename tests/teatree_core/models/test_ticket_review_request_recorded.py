"""A ticket reaches review_requested only once its pull request row records the review request."""

import pytest
from django.test import TestCase

from teatree.core.backend_protocols import ApprovalState
from teatree.core.models import PullRequest, ReviewRequestPost, Ticket
from teatree.core.models.errors import InvalidTransitionError
from teatree.loop.scanners.pr_approvals import PrApprovalScanner

URL = "https://github.com/o/r/pull/90"


class _UnapprovedHost:
    def get_mr_approvals(self, *, repo: str, pr_iid: int) -> ApprovalState:
        return ApprovalState(approvals_left=1, approved_by=[], unresolved_resolvable=0, count=0, required=1)


class TestTheReviewRequestNeedsTheRecordedRequest(TestCase):
    def setUp(self) -> None:
        self.ticket = Ticket.objects.create(overlay="teatree", issue_url="https://x/90", state=Ticket.State.PR_OPENED)
        self.pr = PullRequest.objects.record_opened(ticket=self.ticket, url=URL)

    def test_the_transition_is_refused_while_the_pr_row_has_no_review_requested_at(self) -> None:
        with pytest.raises(InvalidTransitionError, match="no recorded review request"):
            self.ticket.request_review()

        self.ticket.refresh_from_db()
        assert self.ticket.state == Ticket.State.PR_OPENED

    def test_the_posted_review_request_moves_the_pr_row_and_then_the_ticket(self) -> None:
        ReviewRequestPost.objects.create(
            mr_url=URL, overlay="teatree", slack_channel_id="C1", slack_thread_ts="1794375000.000100"
        )

        PrApprovalScanner(overlay="teatree", host=_UnapprovedHost()).scan()

        self.pr.refresh_from_db()
        self.ticket.refresh_from_db()
        assert self.pr.review_requested_at is not None
        assert self.ticket.state == Ticket.State.REVIEW_REQUESTED

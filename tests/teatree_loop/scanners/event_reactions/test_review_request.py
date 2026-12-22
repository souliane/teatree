"""An approval or its withdrawal moves the followed rows of the merge request by reaction, on live approvals.

The ingest entry point, the registry, the claim and the approval poll's own decision run for real on stored sample
payloads; only the code host is faked.
"""

from unittest.mock import patch

from teatree.core.backend_protocols import ApprovalState
from teatree.core.models import PullRequest
from teatree.loop.scanners.event_handler_types import HandlingOutcome
from teatree.loop.scanners.pr_approvals import PrApprovalScanner
from tests.teatree_loop.scanners.event_reactions._merge_request_events import (
    IID,
    MergeRequestEventCase,
    delivered,
    merge_request_webhook,
    polled,
)

APPROVED = ApprovalState(approvals_left=0, approved_by=["bob"], unresolved_resolvable=0, count=1, required=1)
WITHDRAWN = ApprovalState(approvals_left=1, approved_by=[], unresolved_resolvable=0, count=0, required=1)


class FakeCodeHost:
    def __init__(self, approvals: ApprovalState) -> None:
        self.approvals = approvals
        self.reads: list[int] = []

    def get_mr_approvals(self, *, repo: str, pr_iid: int) -> ApprovalState:
        _ = repo
        self.reads.append(pr_iid)
        return self.approvals


class ApprovalCase(MergeRequestEventCase):
    forge_approvals = APPROVED

    def setUp(self) -> None:
        super().setUp()
        self.host = FakeCodeHost(self.forge_approvals)
        self.enterContext(patch("teatree.core.backend_factory.code_host_from_overlay", return_value=self.host))

    def current_row_state(self) -> str:
        self.row.refresh_from_db()
        return self.row.state


class TestAnApprovedMergeRequest(ApprovalCase):
    initial_row_state = PullRequest.State.REVIEW_REQUESTED

    def test_its_delivery_approves_the_row_and_a_poll_tick_after_it_finds_nothing_left(self) -> None:
        assert self.deliver(delivered(merge_request_webhook("approved"))) == [HandlingOutcome.PROCESSED]

        assert self.current_row_state() == PullRequest.State.APPROVED
        assert PrApprovalScanner(host=self.host).scan() == []
        assert self.current_row_state() == PullRequest.State.APPROVED

    def test_an_event_the_forge_now_contradicts_approves_nothing(self) -> None:
        self.host.approvals = WITHDRAWN

        self.deliver(delivered(merge_request_webhook("approved")))

        assert self.current_row_state() == PullRequest.State.REVIEW_REQUESTED

    def test_a_merge_request_no_row_follows_reads_no_approval(self) -> None:
        self.deliver(delivered(merge_request_webhook("approved", iid=99)))

        assert self.host.reads == []
        assert self.current_row_state() == PullRequest.State.REVIEW_REQUESTED

    def test_a_poll_of_the_same_change_is_a_duplicate_and_reads_nothing_more(self) -> None:
        self.deliver(delivered(merge_request_webhook("approved")))
        self.deliver(polled("approved", actor="colleague"))

        assert self.host.reads == [IID]


class TestAWithdrawnApproval(ApprovalCase):
    forge_approvals = WITHDRAWN
    initial_row_state = PullRequest.State.APPROVED

    def test_its_delivery_sends_the_row_back_to_review_requested(self) -> None:
        assert self.deliver(delivered(merge_request_webhook("unapproved"))) == [HandlingOutcome.PROCESSED]

        assert self.current_row_state() == PullRequest.State.REVIEW_REQUESTED

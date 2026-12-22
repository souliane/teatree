"""A GitLab event brings forward the loop of every poller that would read its merge request, and decides nothing.

Each case runs the poller's own selection (the real scanner over a counting forge fake, or the queryset the
scanner reads) and the event handler over the same rows, and compares which merge request each one picks.
"""

import itertools
from dataclasses import dataclass, field
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone

from teatree.core.backend_protocols import ApprovalState, PrOpenState
from teatree.core.models import Mode, ModeOverride, PullRequest, ReviewRequestPost, Ticket
from teatree.core.views._webhook_persistence import reset_wake_floor
from teatree.loop.incoming_event_handling import MERGE_REQUEST_CHANGED, handle_incoming_event
from teatree.loop.job_identity import Domain
from teatree.loop.scanners import event_handlers
from teatree.loop.scanners.event_handler_types import EventHandler, HandlingOutcome
from teatree.loop.scanners.pr_approvals import PrApprovalScanner
from teatree.loop.scanners.reviewed_pr_head import ReviewedPrHeadJudge
from teatree.loops.timer_chains import enqueue_loop_timer, pending_loop_timers
from tests._declared_repos import declaring, entry
from tests._incoming_event_handlers import TASKS_SETTING, loop_row
from tests.teatree_loop.test_incoming_event_handling_gitlab_families import IID, PROJECT, _event

SHIP, INBOX, REVIEW, FOLLOWUP = (
    Domain.SHIP.value,
    Domain.INBOX.value,
    Domain.REVIEW.value,
    Domain.FOLLOWUP.value,
)
LOOPS = (SHIP, INBOX, REVIEW, FOLLOWUP)
ADMITTED = (*LOOPS, Domain.HOUSEKEEPING.value)
URL = f"https://gitlab.example.com/{PROJECT}/-/merge_requests/{IID}"
HEAD = "a" * 40
_KEYS = itertools.count(1)


@dataclass
class CountingForge:
    approval_reads: list[int] = field(default_factory=list)
    head_reads: list[int] = field(default_factory=list)

    def get_mr_approvals(self, *, repo: str, pr_iid: int) -> ApprovalState:
        del repo
        self.approval_reads.append(pr_iid)
        return ApprovalState(approvals_left=1, approved_by=[], unresolved_resolvable=0, count=0, required=1)

    def fetch_live_head_sha(self, *, slug: str, pr_id: int) -> str:
        del slug
        self.head_reads.append(pr_id)
        return HEAD

    def get_pr_open_state(self, *, pr_url: str) -> PrOpenState:
        del pr_url
        return PrOpenState.OPEN


@override_settings(USE_TZ=True, TASKS=TASKS_SETTING)
class ReactionTestCase(TestCase):
    def setUp(self) -> None:
        reset_wake_floor()
        self.far = timezone.now() + timezone.timedelta(hours=1)
        for loop in ADMITTED:
            loop_row(loop)
            enqueue_loop_timer(loop, run_after=self.far)
        Mode.objects.update_or_create(name="stub-preset", defaults={"entries": dict.fromkeys(ADMITTED, True)})
        ModeOverride.objects.set_override("stub-preset", reason="the loops this test brings forward")
        self.enterContext(patch("teatree.loop.incoming_event_handling.broadcast_scanners", return_value=[]))
        self.forge = CountingForge()

    def pull_request(self, state: str, *, role: str = Ticket.Role.AUTHOR) -> None:
        ticket = Ticket.objects.create(issue_url=f"https://gitlab.example.com/{PROJECT}/-/issues/1", role=role)
        row = PullRequest.objects.create(ticket=ticket, url=URL, repo=PROJECT, iid=str(IID))
        PullRequest.objects.filter(pk=row.pk).update(state=state)

    def brought_forward(self, kind: str, action: str, **attributes: object) -> set[str]:
        event = _event(kind, action, f"{kind}-{next(_KEYS)}", **attributes)
        assert handle_incoming_event(event) is HandlingOutcome.PROCESSED
        return {loop for loop in LOOPS if pending_loop_timers(loop)[0].run_after <= timezone.now()}


class TestApprovals(ReactionTestCase):
    def poller_reads(self) -> bool:
        PrApprovalScanner(host=self.forge).scan()
        return self.forge.approval_reads == [IID]

    def test_a_row_waiting_for_review_is_read_by_the_poller_and_woken_by_the_event(self) -> None:
        self.pull_request(PullRequest.State.REVIEW_REQUESTED)

        assert self.poller_reads()
        assert INBOX in self.brought_forward("merge_request", "approved")

    def test_an_approved_row_is_read_by_the_poller_and_woken_by_the_event(self) -> None:
        self.pull_request(PullRequest.State.APPROVED)

        assert self.poller_reads()
        assert INBOX in self.brought_forward("merge_request", "unapproved")

    def test_a_merged_row_is_read_by_neither(self) -> None:
        self.pull_request(PullRequest.State.MERGED)

        assert not self.poller_reads()
        assert INBOX not in self.brought_forward("merge_request", "approved")


class TestReviewerNewHeads(ReactionTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(declaring([entry("project", PROJECT, actions=["read", "review"])]))

    def reviewed(self, *, role: str) -> None:
        ticket = Ticket.objects.create(
            issue_url=URL, role=role, extra={"reviewed_sha": HEAD, "last_review_state": "approved"}
        )
        Ticket.objects.filter(pk=ticket.pk).update(state=Ticket.State.REVIEW_DELIVERED)

    def poller_reads(self) -> bool:
        judge = ReviewedPrHeadJudge(host=self.forge)
        for ticket in judge.watched(URL):
            judge.judge(ticket)
        return self.forge.head_reads == [IID]

    def test_a_merge_request_we_reviewed_is_read_by_the_poller_and_woken_by_a_push(self) -> None:
        self.reviewed(role=Ticket.Role.REVIEWER)

        assert self.poller_reads()
        assert REVIEW in self.brought_forward("merge_request", "update", oldrev="b" * 40)

    def test_a_merge_request_nobody_here_reviewed_is_read_by_neither(self) -> None:
        self.reviewed(role=Ticket.Role.AUTHOR)

        assert not self.poller_reads()
        assert REVIEW not in self.brought_forward("merge_request", "update", oldrev="b" * 40)


class TestReviewNag(ReactionTestCase):
    def request(self, *, done: bool) -> None:
        ReviewRequestPost.objects.create(
            mr_url=URL,
            overlay="",
            slack_channel_id="C0REVIEWS01",
            slack_thread_ts="1.1",
            done_at=timezone.now() if done else None,
        )

    @staticmethod
    def poller_reads() -> bool:
        return ReviewRequestPost.objects.awaiting_review().filter(mr_url=URL).exists()

    def test_an_open_review_request_is_read_by_the_poller_and_woken_by_the_event(self) -> None:
        self.request(done=False)

        assert self.poller_reads()
        assert FOLLOWUP in self.brought_forward("merge_request", "approved")

    def test_a_finished_review_request_is_read_by_neither(self) -> None:
        self.request(done=True)

        assert not self.poller_reads()
        assert FOLLOWUP not in self.brought_forward("merge_request", "approved")


class TestOwnMergeRequests(ReactionTestCase):
    """Own state, conflicts, the sweep and own merge decisions all read the open merge requests we authored."""

    def test_an_open_own_merge_request_brings_the_ship_and_follow_up_loops_forward(self) -> None:
        self.pull_request(PullRequest.State.OPEN)

        assert {SHIP, FOLLOWUP} <= self.brought_forward("merge_request", "update")

    def test_a_finished_pipeline_brings_the_merge_decision_forward_too(self) -> None:
        self.pull_request(PullRequest.State.APPROVED)

        assert {SHIP, FOLLOWUP} <= self.brought_forward("pipeline", "success", id=900, status="success")

    def test_a_note_brings_only_the_ship_loop_forward(self) -> None:
        self.pull_request(PullRequest.State.OPEN)

        assert self.brought_forward("note", "create", id=50) == {SHIP}

    def test_a_merged_own_merge_request_brings_nothing_forward(self) -> None:
        self.pull_request(PullRequest.State.MERGED)

        assert self.brought_forward("merge_request", "merge") == set()

    def test_a_merge_request_we_only_review_does_not_reach_the_ship_loop(self) -> None:
        self.pull_request(PullRequest.State.OPEN, role=Ticket.Role.REVIEWER)

        assert SHIP not in self.brought_forward("merge_request", "update")


class TestOneHandlerPerPush(TestCase):
    def test_a_push_to_a_merge_request_has_exactly_one_handler(self) -> None:
        assert event_handlers.HANDLERS.lookup("gitlab", "merge_request", "update") is MERGE_REQUEST_CHANGED

        second = EventHandler(
            source="gitlab",
            event_name="merge_request",
            actions=frozenset({"update"}),
            loop=SHIP,
            handle=lambda event: [],
        )
        with self.assertRaisesMessage(ValueError, "already registered"):
            event_handlers.HANDLERS.register(second)

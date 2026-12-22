"""A SHA move on an approved colleague MR must still schedule a review.

``ReviewerPrsScanner`` emits ``reviewer_pr.new_sha`` correctly when the head
moves, but on that same branch it advanced the cached ``reviewed_sha`` to the
NEW head while keeping the terminal ``last_review_state`` from the OLD one.
``persistence._handle_reviewer`` then saw ``reviewed_sha == head_sha``, skipped
its own ``last_review_state`` reset, and ``review_discharged_at``
suppressed the dispatch — no reviewing task, and the backup
``ReviewedPrHeadJudge`` silent too because the discharged SHA now equalled
the live head. The signal is the pre-fix code's correct half, so asserting on
the signal kind proves nothing: these drive scan -> dispatch ->
persist_agent_actions and assert on the Task.

The precondition is ordinary, not exotic: a GitLab MR-list payload carries no
``approvers``/``notes``, so an MR the user already approved still passes
``should_review_candidate_reasons``, and the scanner's own cache is what
recorded that approval.
"""

from dataclasses import dataclass, field

from teatree.core.backend_protocols import PrOpenState, ReviewState
from teatree.core.models.task import Task
from teatree.core.models.ticket import Ticket
from teatree.loop.dispatch import dispatch
from teatree.loop.persistence import persist_agent_actions
from teatree.loop.scanners.reviewer_prs import ReviewerPrsScanner
from teatree.types import RawAPIDict
from tests._declared_repos import declaring, entry
from tests._owner_aliases import OwnerNamedCase
from tests._pr_open_state_stub import pr_open_state

OLD_SHA = "a" * 40
NEW_SHA = "b" * 40
MR_URL = "https://gitlab.example.com/team/project/-/merge_requests/13"
REVIEWER = "reviewer-bot"
REVIEWED_REPOSITORY = entry("project", "team/project", actions=["read", "review"])


@dataclass
class FakeCodeHost:
    """In-memory ``CodeHostBackend`` covering the surface this scanner touches."""

    review_requested_prs: list[RawAPIDict] = field(default_factory=list)
    review_state: ReviewState = ReviewState.APPROVED

    def current_user(self) -> str:
        return REVIEWER

    def get_pr_author(self, *, pr_url: str) -> str:
        _ = pr_url
        return "colleague"

    def list_review_requested_prs(self, *, reviewer: str, updated_after: str | None = None) -> list[RawAPIDict]:
        _ = (reviewer, updated_after)
        return self.review_requested_prs

    def get_review_state(self, *, pr_url: str, reviewer: str) -> ReviewState:
        _ = (pr_url, reviewer)
        return self.review_state

    def get_pr_open_state(self, *, pr_url: str) -> PrOpenState:
        _ = pr_url
        return PrOpenState.OPEN


def _colleague_mr(head: str) -> RawAPIDict:
    """A GitLab MR-list payload: no ``approvers``, no ``notes`` — the live shape."""
    return {"web_url": MR_URL, "sha": head, "state": "opened", "author": {"username": "colleague"}}


def _scanner(head: str) -> ReviewerPrsScanner:
    return ReviewerPrsScanner(
        host=FakeCodeHost(review_requested_prs=[_colleague_mr(head)]),
        overlay_name="team-overlay",
    )


def _seed_approved_reviewer_ticket() -> Ticket:
    ticket = Ticket.objects.create(
        issue_url=MR_URL,
        overlay="team-overlay",
        role=Ticket.Role.REVIEWER,
        extra={"reviewed_sha": OLD_SHA, "last_review_state": ReviewState.APPROVED.value},
    )
    Ticket.objects.filter(pk=ticket.pk).update(state=Ticket.State.REVIEW_DELIVERED)
    ticket.refresh_from_db()
    return ticket


class TestNewHeadOnAnApprovedMrSchedulesAReview(OwnerNamedCase):
    def setUp(self) -> None:
        self.enterContext(pr_open_state(PrOpenState.OPEN))
        self.enterContext(declaring([REVIEWED_REPOSITORY]))

    def test_a_reviewing_task_is_created(self) -> None:
        _seed_approved_reviewer_ticket()

        created = persist_agent_actions(dispatch(_scanner(NEW_SHA).scan()))

        assert [task.phase for task in created] == ["reviewing"]
        assert Task.objects.filter(phase="reviewing", ticket__issue_url=MR_URL).count() == 1

    def test_the_stale_approval_is_dropped_when_the_review_task_is_created(self) -> None:
        """The recorded APPROVED belonged to the OLD head — carrying it forward is the defect."""
        ticket = _seed_approved_reviewer_ticket()

        persist_agent_actions(dispatch(_scanner(NEW_SHA).scan()))

        ticket.refresh_from_db()
        assert (ticket.extra or {}).get("reviewed_sha") == NEW_SHA
        assert not (ticket.extra or {}).get("last_review_state")

    def test_an_unchanged_head_at_a_terminal_state_schedules_nothing(self) -> None:
        """Anti-vacuous control: the at-head dedup must survive the fix."""
        _seed_approved_reviewer_ticket()

        created = persist_agent_actions(dispatch(_scanner(OLD_SHA).scan()))

        assert created == []
        assert Task.objects.filter(phase="reviewing").count() == 0


NEWER_SHA = "c" * 40


class TestTheHeadIsRecordedOnlyWithItsReviewTask(OwnerNamedCase):
    """A scanner run whose signals are thrown away must leave the head unrecorded, so the next run asks again."""

    def setUp(self) -> None:
        self.enterContext(pr_open_state(PrOpenState.OPEN))
        self.enterContext(declaring([REVIEWED_REPOSITORY]))

    def test_a_dropped_signal_is_emitted_again_on_the_next_run(self) -> None:
        _seed_approved_reviewer_ticket()

        _scanner(NEW_SHA).scan()
        created = persist_agent_actions(dispatch(_scanner(NEW_SHA).scan()))

        assert [task.phase for task in created] == ["reviewing"]

    def test_the_scan_alone_records_nothing(self) -> None:
        ticket = _seed_approved_reviewer_ticket()

        _scanner(NEW_SHA).scan()

        ticket.refresh_from_db()
        assert (ticket.extra or {}).get("reviewed_sha") == OLD_SHA

    def test_two_racing_runs_create_one_review_task(self) -> None:
        _seed_approved_reviewer_ticket()
        first, second = _scanner(NEW_SHA).scan(), _scanner(NEW_SHA).scan()

        created = persist_agent_actions(dispatch(first)) + persist_agent_actions(dispatch(second))

        assert len(created) == 1
        assert Task.objects.filter(phase="reviewing", ticket__issue_url=MR_URL).count() == 1

    def test_a_recorded_head_with_its_task_is_not_offered_again(self) -> None:
        _seed_approved_reviewer_ticket()
        persist_agent_actions(dispatch(_scanner(NEW_SHA).scan()))
        Task.objects.filter(phase="reviewing").update(status=Task.Status.COMPLETED)

        assert [s.kind for s in _scanner(NEW_SHA).scan() if s.kind.startswith("reviewer_pr.new")] == []

    def test_a_head_moved_after_the_review_task_gets_a_new_task(self) -> None:
        ticket = _seed_approved_reviewer_ticket()
        persist_agent_actions(dispatch(_scanner(NEW_SHA).scan()))
        Task.objects.filter(phase="reviewing").update(status=Task.Status.COMPLETED)

        created = persist_agent_actions(dispatch(_scanner(NEWER_SHA).scan()))

        ticket.refresh_from_db()
        assert [task.phase for task in created] == ["reviewing"]
        assert (ticket.extra or {}).get("reviewed_sha") == NEWER_SHA
        assert Task.objects.filter(phase="reviewing", ticket__issue_url=MR_URL).count() == 2

    def test_a_declined_review_leaves_the_head_unrecorded(self) -> None:
        ticket = _seed_approved_reviewer_ticket()

        with pr_open_state(PrOpenState.UNKNOWN):
            persist_agent_actions(dispatch(_scanner(NEW_SHA).scan()))

        ticket.refresh_from_db()
        assert (ticket.extra or {}).get("reviewed_sha") == OLD_SHA
        assert Task.objects.filter(phase="reviewing").count() == 0

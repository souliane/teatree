"""A factory MR opens only on a merge_safe self-review of the exact head it ships."""

import tempfile
from pathlib import Path
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from teatree.agents.review_verdict_brief import reviewed_heads_brief_lines
from teatree.core.factory.task_relevance import irrelevance_reason
from teatree.core.management.commands._ensure_pr_self_review import owed_self_review
from teatree.core.models import Task, TaskAttempt, Ticket, task_phase_disposition
from teatree.core.models.self_review import MAX_GATE_REVIEWS_PER_HEAD, SelfReview
from teatree.core.models.task_phase_disposition import advance_self_reviewed_ticket, advance_shipped_ticket
from teatree.core.runners.ship import resolve_ship_worktree
from tests._git_repo import make_git_repo, run_git
from tests.factories import WorktreeFactory
from tests.teatree_core._self_review_helpers import (
    author_ticket,
    completed_self_review,
    completed_self_review_of_repos,
    head,
    self_review_result,
)
from tests.teatree_core.conftest import record_maker_review_for_test
from tests.teatree_core.models._shared import _init_repo_with_branch

SHIP_HEAD = head(7)


def _pending_reviews(ticket: Ticket) -> list[Task]:
    return list(ticket.tasks.filter(phase="reviewing", status=Task.Status.PENDING))


class TestOwedBeforeOpen(TestCase):
    def test_a_merge_safe_review_of_the_shipped_head_lets_the_mr_open(self) -> None:
        ticket = author_ticket(state=Ticket.State.SELF_REVIEWED)
        completed_self_review(ticket, "merge_safe", reviewed_sha=SHIP_HEAD)

        assert SelfReview.owed_before_open(ticket, SHIP_HEAD) == ""
        assert _pending_reviews(ticket) == []

    def test_an_abbreviated_reviewed_sha_matches_its_full_head(self) -> None:
        ticket = author_ticket(state=Ticket.State.SELF_REVIEWED)
        completed_self_review(ticket, "merge_safe", reviewed_sha=SHIP_HEAD[:9])

        assert SelfReview.owed_before_open(ticket, SHIP_HEAD) == ""

    def test_no_review_queues_one_reviewing_task_for_that_head(self) -> None:
        ticket = author_ticket(state=Ticket.State.SELF_REVIEWED)

        first = SelfReview.owed_before_open(ticket, SHIP_HEAD)
        second = SelfReview.owed_before_open(ticket, SHIP_HEAD)

        [queued] = _pending_reviews(ticket)
        assert SHIP_HEAD[:12] in first
        assert f"reviewing task {queued.pk}" in first
        assert first == second

    def test_a_review_of_an_earlier_head_does_not_cover_the_shipped_one(self) -> None:
        ticket = author_ticket(state=Ticket.State.SELF_REVIEWED)
        completed_self_review(ticket, "merge_safe", reviewed_sha=head(1))

        assert SelfReview.owed_before_open(ticket, SHIP_HEAD)
        assert len(_pending_reviews(ticket)) == 1

    def test_a_hold_at_the_head_refuses_without_a_second_review(self) -> None:
        ticket = author_ticket(state=Ticket.State.SELF_REVIEWED)
        completed_self_review(ticket, "hold", reviewed_sha=SHIP_HEAD)

        assert "HOLD" in SelfReview.owed_before_open(ticket, SHIP_HEAD)
        assert _pending_reviews(ticket) == []

    def test_an_unreadable_head_refuses_and_queues_nothing(self) -> None:
        ticket = author_ticket(state=Ticket.State.SELF_REVIEWED)
        completed_self_review(ticket, "merge_safe", reviewed_sha=SHIP_HEAD)

        assert "could not be read" in SelfReview.owed_before_open(ticket, "")
        assert _pending_reviews(ticket) == []

    def test_a_reviewer_ticket_owes_nothing(self) -> None:
        ticket = Ticket.objects.create(overlay="test", role=Ticket.Role.REVIEWER, state=Ticket.State.SELF_REVIEWED)

        assert SelfReview.owed_before_open(ticket, SHIP_HEAD) == ""


def _finish_without_judging(task: Task, *, reviewed_sha: str) -> None:
    task.status = Task.Status.COMPLETED
    task.save(update_fields=["status"])
    TaskAttempt.objects.create(
        task=task,
        ended_at=timezone.now(),
        exit_code=0,
        result=self_review_result("merge_safe", reviewed_sha=reviewed_sha),
    )


class TestOneReviewedHeadPerRepo(TestCase):
    def test_a_review_naming_each_repo_head_covers_each_repo_at_its_own_head(self) -> None:
        ticket = author_ticket(state=Ticket.State.SELF_REVIEWED)
        completed_self_review_of_repos(ticket, {"org/first": head(1), "org/second": head(2)})

        assert SelfReview.owed_before_open(ticket, head(1), repo="org/first") == ""
        assert SelfReview.owed_before_open(ticket, head(2), repo="org/second") == ""
        assert _pending_reviews(ticket) == []

    def test_a_repo_is_not_covered_by_the_head_reviewed_in_another_repo(self) -> None:
        ticket = author_ticket(state=Ticket.State.SELF_REVIEWED)
        completed_self_review_of_repos(ticket, {"org/first": head(1), "org/second": head(2)})

        assert SelfReview.owed_before_open(ticket, head(1), repo="org/second", queue_review=False)

    def test_a_review_of_the_first_checkout_alone_queues_one_naming_the_second_repo_and_head(self) -> None:
        ticket = author_ticket(state=Ticket.State.SELF_REVIEWED)
        completed_self_review(ticket, "merge_safe", reviewed_sha=head(1))

        assert SelfReview.owed_before_open(ticket, head(2), repo="org/second")

        [queued] = _pending_reviews(ticket)
        assert "repo=org/second" in queued.execution_reason
        assert f"head={head(2)}" in queued.execution_reason

    def test_reviews_that_never_judge_the_head_stop_being_queued_at_the_bound(self) -> None:
        ticket = author_ticket(state=Ticket.State.SELF_REVIEWED)
        for _ in range(MAX_GATE_REVIEWS_PER_HEAD):
            SelfReview.owed_before_open(ticket, head(2), repo="org/second")
            [queued] = _pending_reviews(ticket)
            _finish_without_judging(queued, reviewed_sha=head(1))

        refusal = SelfReview.owed_before_open(ticket, head(2), repo="org/second")

        assert "no further review is queued" in refusal
        assert _pending_reviews(ticket) == []

    def test_a_hold_of_an_earlier_head_owes_a_review_of_the_moved_head_up_to_the_bound(self) -> None:
        ticket = author_ticket(state=Ticket.State.SELF_REVIEWED)
        completed_self_review(ticket, "hold", reviewed_sha=head(1))
        for _ in range(MAX_GATE_REVIEWS_PER_HEAD):
            SelfReview.owed_before_open(ticket, head(2))
            [queued] = _pending_reviews(ticket)
            _finish_without_judging(queued, reviewed_sha=head(1))

        refusal = SelfReview.owed_before_open(ticket, head(2))

        assert SelfReview.open_hold_for(ticket, head=head(2)) is None
        assert "no further review is queued" in refusal
        assert _pending_reviews(ticket) == []

    def test_the_bound_is_per_head(self) -> None:
        ticket = author_ticket(state=Ticket.State.SELF_REVIEWED)
        for _ in range(MAX_GATE_REVIEWS_PER_HEAD):
            SelfReview.owed_before_open(ticket, head(2), repo="org/second")
            [queued] = _pending_reviews(ticket)
            _finish_without_judging(queued, reviewed_sha=head(1))

        SelfReview.owed_before_open(ticket, head(3), repo="org/second")

        assert len(_pending_reviews(ticket)) == 1


class TestEnsurePrReadsItsOwnRepo(TestCase):
    def setUp(self) -> None:
        self.repo = make_git_repo(Path(self.enterContext(tempfile.TemporaryDirectory())) / "second")
        self.tip = run_git(self.repo, "rev-parse", "HEAD")
        self.branch = run_git(self.repo, "rev-parse", "--abbrev-ref", "HEAD")

    def _ticket(self, state: str) -> Ticket:
        ticket = author_ticket(state=state)
        WorktreeFactory(ticket=ticket, repo_path="org/first", branch=self.branch)
        WorktreeFactory(
            ticket=ticket, repo_path="org/second", branch=self.branch, extra={"worktree_path": str(self.repo)}
        )
        return ticket

    def _owed(self, ticket: Ticket) -> str:
        return owed_self_review(ticket, str(self.repo), self.branch, "org/second")

    def test_the_second_repo_opens_on_the_review_of_its_own_tip(self) -> None:
        ticket = self._ticket(Ticket.State.PR_OPENED)
        completed_self_review_of_repos(ticket, {"org/first": head(1), "org/second": self.tip})

        assert self._owed(ticket) == ""

    def test_a_shipped_ticket_queues_the_review_of_the_second_repo_tip(self) -> None:
        ticket = self._ticket(Ticket.State.PR_OPENED)
        completed_self_review(ticket, "merge_safe", reviewed_sha=head(1))

        assert self.tip[:12] in self._owed(ticket)

        [queued] = _pending_reviews(ticket)
        assert f"head={self.tip}" in queued.execution_reason
        queued.claim(claimed_by="worker-1")
        queued.refresh_from_db()
        assert queued.status == Task.Status.CLAIMED

    def test_a_push_before_the_ticket_is_self_reviewed_queues_nothing(self) -> None:
        ticket = self._ticket(Ticket.State.TESTED)

        assert self._owed(ticket)
        assert _pending_reviews(ticket) == []

    def test_the_reviewer_is_asked_for_one_head_per_repo(self) -> None:
        ticket = self._ticket(Ticket.State.SELF_REVIEWED)
        ticket.worktrees.filter(repo_path="org/first").update(extra={"worktree_path": "/checkouts/first"})
        task = Task.objects.create(ticket=ticket, session=ticket.sessions.create(agent_id="review"), phase="reviewing")

        brief = "\n".join(reviewed_heads_brief_lines(task))

        assert '"reviewed_heads"' in brief
        assert "org/first: /checkouts/first" in brief
        assert f"org/second: {self.repo}" in brief


class TestTheLoopPathShipsOnlyAReviewedHead(TestCase):
    def setUp(self) -> None:
        repo = make_git_repo(Path(self.enterContext(tempfile.TemporaryDirectory())) / "wt")
        self.live = run_git(repo, "rev-parse", "HEAD")
        self.ticket = author_ticket(state=Ticket.State.SELF_REVIEWED)
        WorktreeFactory(ticket=self.ticket, extra={"worktree_path": str(repo)})

    def _shipping_task(self) -> Task:
        session = self.ticket.find_phase_session() or self.ticket.sessions.create(agent_id="shipping")
        for phase in ("testing", "reviewing", "retro"):
            session.visit_phase(phase)
        return Task.objects.create(ticket=self.ticket, session=session, phase="shipping")

    def test_shipping_without_a_review_of_the_live_head_queues_it_and_stays_put(self) -> None:
        completed_self_review(self.ticket, "merge_safe", reviewed_sha=head(1))

        assert advance_shipped_ticket(self._shipping_task(), self.ticket) is False

        self.ticket.refresh_from_db()
        assert self.ticket.state == Ticket.State.SELF_REVIEWED
        assert len(_pending_reviews(self.ticket)) == 1

    def test_shipping_after_a_review_of_the_live_head_opens(self) -> None:
        completed_self_review(self.ticket, "merge_safe", reviewed_sha=self.live)

        assert advance_shipped_ticket(self._shipping_task(), self.ticket) is True

        self.ticket.refresh_from_db()
        assert self.ticket.state == Ticket.State.PR_OPENED

    def test_a_passing_review_of_the_live_head_re_drives_shipping(self) -> None:
        record_maker_review_for_test(self.ticket, self.live)
        review = completed_self_review(self.ticket, "merge_safe", reviewed_sha=self.live)

        assert advance_self_reviewed_ticket(review, self.ticket) is True

        assert self.ticket.tasks.filter(phase="shipping", parent_task=review).exists()

    def test_a_held_review_queues_its_rework_and_no_shipping(self) -> None:
        review = completed_self_review(self.ticket, "hold", reviewed_sha=self.live)

        assert advance_self_reviewed_ticket(review, self.ticket) is False

        assert not self.ticket.tasks.filter(phase="shipping").exists()
        [rework] = self.ticket.tasks.filter(phase="coding", parent_task=review)
        assert rework.status == Task.Status.PENDING

    def test_a_replayed_held_review_queues_one_rework(self) -> None:
        review = completed_self_review(self.ticket, "hold", reviewed_sha=self.live)

        advance_self_reviewed_ticket(review, self.ticket)
        advance_self_reviewed_ticket(review, self.ticket)

        assert self.ticket.tasks.filter(phase="coding", parent_task=review).count() == 1

    def test_a_review_queued_for_an_open_mr_drives_no_transition_wherever_the_ticket_stands(self) -> None:
        ticket = Ticket.objects.create(issue_url="auto:feat-q", overlay="test")
        SelfReview.owed_before_open(ticket, head(1))
        [review] = _pending_reviews(ticket)
        before = ticket.state

        with patch.object(task_phase_disposition, "escalate_unmatched_phase_transition") as escalate:
            assert advance_self_reviewed_ticket(review, ticket) is False

        escalate.assert_not_called()
        ticket.refresh_from_db()
        assert ticket.state == before

    def test_the_queued_review_is_claimable_on_the_self_reviewed_ticket(self) -> None:
        SelfReview.owed_before_open(self.ticket, head(1))

        [queued] = _pending_reviews(self.ticket)
        assert irrelevance_reason(queued) is None


class TestTheLoopPathReadsTheCheckoutCarryingTheChange(TestCase):
    def _ship_over(self, *commits_ahead: int, issue_number: int = 5076) -> list[str]:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.ticket = author_ticket(
            state=Ticket.State.SELF_REVIEWED, issue_url=f"https://github.com/souliane/teatree/issues/{issue_number}"
        )
        heads = []
        for index, ahead in enumerate(commits_ahead):
            checkout = root / f"checkout{index}"
            _init_repo_with_branch(checkout, branch="feature", commits_ahead=ahead)
            heads.append(run_git(checkout, "rev-parse", "HEAD"))
            WorktreeFactory(
                ticket=self.ticket,
                repo_path=f"org/checkout{index}",
                branch="feature",
                extra={"worktree_path": str(checkout)},
            )
        session = self.ticket.find_phase_session() or self.ticket.sessions.create(agent_id="shipping")
        for phase in ("testing", "reviewing", "retro"):
            session.visit_phase(phase)
        self.shipping = Task.objects.create(ticket=self.ticket, session=session, phase="shipping")
        return heads

    def test_a_review_of_the_checkout_carrying_the_change_lets_shipping_open(self) -> None:
        _empty, carrier = self._ship_over(0, 1)
        completed_self_review(self.ticket, "merge_safe", reviewed_sha=carrier)

        assert advance_shipped_ticket(self.shipping, self.ticket) is True

        self.ticket.refresh_from_db()
        assert self.ticket.state == Ticket.State.PR_OPENED
        assert _pending_reviews(self.ticket) == []

    def test_a_review_of_the_empty_first_checkout_does_not_cover_the_one_carrying_the_change(self) -> None:
        empty, carrier = self._ship_over(0, 1)
        completed_self_review(self.ticket, "merge_safe", reviewed_sha=empty)

        assert advance_shipped_ticket(self.shipping, self.ticket) is False

        self.ticket.refresh_from_db()
        assert self.ticket.state == Ticket.State.SELF_REVIEWED
        [queued] = _pending_reviews(self.ticket)
        assert f"head={carrier}" in queued.execution_reason
        assert "repo=org/checkout1" in queued.execution_reason

    def test_with_several_checkouts_ahead_a_review_of_the_dispatch_checkout_lets_shipping_open(self) -> None:
        dispatch, other = self._ship_over(1, 2)
        assert dispatch != other
        completed_self_review(self.ticket, "merge_safe", reviewed_sha=dispatch)

        assert advance_shipped_ticket(self.shipping, self.ticket) is True

        self.ticket.refresh_from_db()
        assert self.ticket.state == Ticket.State.PR_OPENED
        assert _pending_reviews(self.ticket) == []

    def test_with_several_checkouts_ahead_a_review_of_another_checkout_queues_one_of_the_dispatch_checkout(
        self,
    ) -> None:
        dispatch, other = self._ship_over(1, 2)
        completed_self_review(self.ticket, "merge_safe", reviewed_sha=other)

        assert advance_shipped_ticket(self.shipping, self.ticket) is False

        self.ticket.refresh_from_db()
        assert self.ticket.state == Ticket.State.SELF_REVIEWED
        [queued] = _pending_reviews(self.ticket)
        assert f"head={dispatch}" in queued.execution_reason
        assert "repo=org/checkout0" in queued.execution_reason

    def test_the_push_target_is_the_checkout_the_review_covered(self) -> None:
        for number, names_the_empty_checkout in enumerate((True, False)):
            with self.subTest(names_the_empty_checkout=names_the_empty_checkout):
                _empty, carrier = self._ship_over(0, 1, issue_number=5100 + number)
                empty_row, carrier_row = self.ticket.worktrees.order_by("pk")
                if names_the_empty_checkout:
                    self.ticket.merge_extra(
                        set_keys={"ship_invoking_path": empty_row.worktree_path, "ship_invoking_branch": "feature"}
                    )
                completed_self_review(self.ticket, "merge_safe", reviewed_sha=carrier)

                assert advance_shipped_ticket(self.shipping, self.ticket) is True

                self.ticket.refresh_from_db()
                assert resolve_ship_worktree(self.ticket, self.ticket.extra) == carrier_row

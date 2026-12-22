"""Only an unanswered blocking finding sends a self-review back to a coder."""

import tempfile
from pathlib import Path

from django.test import TestCase
from django.utils import timezone

from teatree.core.modelkit.answer_text import FINDING_NOT_REAL, KEEP_CLOSED_AND_RETRY
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.modelkit.question_card import QuestionCard
from teatree.core.models import DeferredQuestion, Session, Task, Ticket
from teatree.core.models.blocked_step import parked_question
from teatree.core.models.repeated_hold import APPROACH_MARKER
from teatree.core.models.self_review import SelfReview
from teatree.core.models.task_handoff import RESUME_ANSWER_PREFIX
from teatree.core.models.task_phase_disposition import advance_self_reviewed_ticket, queue_self_review_rework
from tests._git_repo import make_git_repo, run_git
from tests._owner_channel import tap_on_slack
from tests.factories import WorktreeFactory
from tests.teatree_core._self_review_helpers import author_ticket, completed_self_review, head
from tests.teatree_core.conftest import record_maker_review_for_test

SLOT_LIMIT = {"severity": "low", "summary": "cannot be graded from a slot", "kind": "note", "file": "", "line": 0}


def _blocking(summary: str, *, file: str = "src/teatree/x.py", line: int = 3) -> dict[str, object]:
    return {"severity": "high", "summary": summary, "kind": "blocking", "file": file, "line": line}


def _reworked(ticket: Ticket, review: Task, *, status: str = Task.Status.COMPLETED) -> Task:
    session = Session.objects.create(ticket=ticket, agent_id="code")
    return Task.objects.create(ticket=ticket, session=session, phase="coding", status=status, parent_task=review)


def _coding_tasks(ticket: Ticket) -> list[Task]:
    return list(ticket.tasks.filter(phase="coding"))


class TestAnUnverifiedReviewWithNothingBlocking(TestCase):
    def test_it_keeps_the_mr_closed_and_asks_for_no_new_head(self) -> None:
        ticket = author_ticket()
        completed_self_review(ticket, "unverified", findings=[SLOT_LIMIT])

        review = SelfReview.latest_for(ticket)

        assert review is not None
        assert (review.passed, review.requires_new_head) == (False, False)
        assert SelfReview.open_hold_for(ticket) is None

    def test_its_completion_queues_no_coding_round(self) -> None:
        ticket = author_ticket()
        review = completed_self_review(ticket, "unverified", findings=[SLOT_LIMIT])

        assert advance_self_reviewed_ticket(review, ticket) is False

        assert _coding_tasks(ticket) == []
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.TESTED

    def test_the_gate_reviews_that_head_again_instead_of_waiting_for_a_rework(self) -> None:
        ticket = author_ticket(state=Ticket.State.SELF_REVIEWED)
        completed_self_review(ticket, "unverified", findings=[SLOT_LIMIT], reviewed_sha=head(7))

        owed = SelfReview.owed_before_open(ticket, head(7))

        [queued] = ticket.tasks.filter(phase="reviewing", status=Task.Status.PENDING)
        assert f"reviewing task {queued.pk}" in owed
        assert _coding_tasks(ticket) == []

    def test_an_unverified_review_naming_a_blocking_finding_still_asks_for_one_rework(self) -> None:
        ticket = author_ticket()
        review = completed_self_review(ticket, "unverified", findings=[_blocking("wrong total")])

        advance_self_reviewed_ticket(review, ticket)
        advance_self_reviewed_ticket(review, ticket)

        assert SelfReview.open_hold_for(ticket) is not None
        assert [task.parent_task_id for task in _coding_tasks(ticket)] == [review.pk]


class TestAHeldReviewCarriesOverOnlyWhenItsAnswerStands(TestCase):
    def setUp(self) -> None:
        self.repo = make_git_repo(Path(self.enterContext(tempfile.TemporaryDirectory())) / "wt")
        self.held_at = self._commit("src/teatree/x.py", "total = 1\n")
        self.ticket = author_ticket()
        WorktreeFactory(ticket=self.ticket, extra={"worktree_path": str(self.repo)})
        self.first = completed_self_review(
            self.ticket, "hold", findings=[_blocking("wrong total")], reviewed_sha=self.held_at
        )

    def _commit(self, name: str, text: str) -> str:
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        run_git(self.repo, "add", name)
        run_git(self.repo, "commit", "-q", "-m", f"edit {name}")
        return run_git(self.repo, "rev-parse", "HEAD")

    def _held_again(self, *findings: dict[str, object], at: str) -> Task:
        return completed_self_review(self.ticket, "hold", findings=list(findings), reviewed_sha=at)

    def test_a_hold_with_one_unanswered_key_stays_hold(self) -> None:
        _reworked(self.ticket, self.first, status=Task.Status.FAILED)
        self._held_again(_blocking("wrong total"), at=self._commit("src/teatree/other.py", "x = 1\n"))

        assert SelfReview.open_hold_for(self.ticket) is not None

    def test_a_hold_whose_cited_file_changed_since_stays_hold(self) -> None:
        _reworked(self.ticket, self.first)
        self._held_again(_blocking("wrong total"), at=self._commit("src/teatree/x.py", "total = 2\n"))

        assert SelfReview.open_hold_for(self.ticket) is not None

    def test_a_new_blocking_key_on_the_newer_head_stays_hold(self) -> None:
        _reworked(self.ticket, self.first)
        later = self._commit("src/teatree/other.py", "x = 1\n")
        self._held_again(_blocking("wrong total"), _blocking("drops the last row"), at=later)

        assert SelfReview.open_hold_for(self.ticket) is not None

    def _repeated_before_the_changed_approach(self) -> Task:
        _reworked(self.ticket, self.first)
        return self._held_again(_blocking(" Wrong  total", line=9), at=self._commit("src/teatree/other.py", "x = 1\n"))

    def _spend_the_changed_approach(self) -> None:
        session = Session.objects.create(ticket=self.ticket, agent_id="code")
        Task.objects.create(
            ticket=self.ticket,
            session=session,
            phase="coding",
            status=Task.Status.COMPLETED,
            execution_reason=f"{APPROACH_MARKER} 2 times, and the same blocking finding stands.",
        )

    def _repeated(self) -> Task:
        """A blocker repeated again after the factory's own changed-approach round was held as well."""
        _reworked(self.ticket, self.first)
        self._spend_the_changed_approach()
        return self._held_again(_blocking(" Wrong  total", line=9), at=self._commit("src/teatree/other.py", "x = 1\n"))

    def test_the_first_repeat_changes_the_approach_naming_the_finding_and_asks_nobody(self) -> None:
        again = self._repeated_before_the_changed_approach()
        review = SelfReview.of_task(again)
        assert review is not None

        queue_self_review_rework(self.ticket, review)
        queue_self_review_rework(self.ticket, review)

        [rework] = self.ticket.tasks.filter(phase="coding", parent_task=again)
        assert APPROACH_MARKER in rework.execution_reason
        assert "Wrong total" in rework.execution_reason
        assert not DeferredQuestion.objects.exists()

    def test_a_blocker_repeated_after_a_completed_rework_keeps_the_gate_closed(self) -> None:
        again = self._repeated()

        review = SelfReview.of_task(again)

        assert review is not None
        assert (review.verdict, review.passed, review.repeats_a_reworked_blocker) == ("hold", False, True)
        assert SelfReview.open_hold_for(self.ticket) is not None
        assert again.attempts.get().result["review_verdict"]["verdict"] == "hold"

    def test_it_asks_once_through_the_blocked_step_and_queues_no_rework(self) -> None:
        again = self._repeated()
        review = SelfReview.of_task(again)
        assert review is not None

        queue_self_review_rework(self.ticket, review)
        queue_self_review_rework(self.ticket, review)

        [card] = DeferredQuestion.objects.all()
        assert card.dedupe_marker == review.repeat_marker(self.ticket)
        assert card.parked_task is not None
        assert parked_question(self.ticket) == card
        assert card.evidence["decision"] == AdminDecision.IRREVERSIBLE.value
        assert [option.label for option in QuestionCard.from_row(card.evidence, card.options_json).options] == [
            KEEP_CLOSED_AND_RETRY,
            FINDING_NOT_REAL,
        ]
        assert [task.parent_task_id for task in _coding_tasks(self.ticket) if task.parent_task_id] == [self.first.pk]

    def test_the_admins_answer_decides_and_no_answer_leaves_it_closed(self) -> None:
        again = self._repeated()
        review = SelfReview.of_task(again)
        assert review is not None
        asked = DeferredQuestion.objects.create(question="asked", dedupe_marker=review.repeat_marker(self.ticket))

        assert SelfReview.of_task(again).passed is False

        DeferredQuestion.objects.filter(pk=asked.pk).update(
            answered_at=timezone.now(), resolved_via=DeferredQuestion.ResolvedVia.SLACK, answer_text=FINDING_NOT_REAL
        )

        assert SelfReview.of_task(again).passed is True

    def test_an_answer_stored_before_facts_joined_the_key_still_decides(self) -> None:
        again = self._repeated()
        review = SelfReview.of_task(again)
        assert review is not None
        head, _scope, occurrence = review.repeat_marker(self.ticket).rsplit(":", 2)
        DeferredQuestion.objects.create(
            question="asked",
            dedupe_marker=f"{head}:{occurrence}",
            answered_at=timezone.now(),
            resolved_via=DeferredQuestion.ResolvedVia.SLACK,
            answer_text=FINDING_NOT_REAL,
        )

        assert SelfReview.of_task(again).passed is True

    def _replay(self) -> None:
        Task.objects.filter(ticket=self.ticket).replay_orphaned_transitions()

    def _asked(self) -> DeferredQuestion:
        self._replay()
        card = parked_question(self.ticket)
        assert card is not None
        return card

    def _answered(self, answer: str) -> None:
        assert tap_on_slack(self._asked(), answer)

    def _lifecycle_tasks_after(self, task: Task) -> list[str]:
        return list(self.ticket.tasks.filter(pk__gt=task.pk).values_list("phase", flat=True))

    def test_keep_it_closed_and_retry_queues_exactly_one_more_rework_carrying_the_blocker(self) -> None:
        again = self._repeated()
        self._answered(KEEP_CLOSED_AND_RETRY)

        self._replay()
        self._replay()

        [rework] = self.ticket.tasks.filter(phase="coding", parent_task=again)
        assert "total" in rework.execution_reason
        assert not self.ticket.tasks.filter(execution_reason__startswith=RESUME_ANSWER_PREFIX).exists()
        assert SelfReview.open_hold_for(self.ticket) is not None

    def test_with_no_answer_the_replay_changes_nothing(self) -> None:
        again = self._repeated()
        self._asked()

        self._replay()
        self._replay()

        assert self._lifecycle_tasks_after(again) == []
        assert DeferredQuestion.objects.count() == 1
        assert SelfReview.open_hold_for(self.ticket) is not None

    def test_this_finding_is_not_real_lets_the_review_pass_and_schedules_the_next_step_once(self) -> None:
        again = self._repeated()
        self._answered(FINDING_NOT_REAL)
        run_git(self.repo, "checkout", "-q", "-b", self.ticket.worktrees.get().branch)
        run_git(self.repo, "branch", "-f", "main", self.held_at)
        record_maker_review_for_test(self.ticket, run_git(self.repo, "rev-parse", "HEAD"))

        self._replay()
        after_one = self._lifecycle_tasks_after(again)
        self._replay()

        assert SelfReview.open_hold_for(self.ticket) is None
        assert after_one
        assert "coding" not in after_one
        assert self._lifecycle_tasks_after(again) == after_one

    def test_a_head_outside_the_answered_lineage_stays_hold(self) -> None:
        _reworked(self.ticket, self.first)
        run_git(self.repo, "checkout", "-q", "--orphan", "elsewhere")
        self._held_again(_blocking("wrong total"), at=self._commit("src/teatree/other.py", "x = 1\n"))

        assert SelfReview.open_hold_for(self.ticket) is not None

    def test_heads_no_checkout_holds_stay_hold(self) -> None:
        _reworked(self.ticket, self.first)
        self._held_again(_blocking("wrong total"), at=head(2))

        assert SelfReview.open_hold_for(self.ticket) is not None

    def test_a_hold_is_not_answered_by_its_own_rework(self) -> None:
        _reworked(self.ticket, self.first)

        held = SelfReview.open_hold_for(self.ticket)

        assert held is not None
        assert held.task_pk == self.first.pk

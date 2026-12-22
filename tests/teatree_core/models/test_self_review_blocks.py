import tempfile
from pathlib import Path
from unittest.mock import patch

from django.test import TestCase

from teatree.agents.attempt_recorder import record_result_envelope
from teatree.core.modelkit.fix_round_decision import SMALLER_STEPS, SPLIT_ONLY_FOR_SIZE
from teatree.core.modelkit.question_card import QuestionCard
from teatree.core.models import DeferredQuestion, Session, Task, TaskAttempt, Ticket
from teatree.core.models.blocked_step import parked_question
from teatree.core.models.finding_standard import RUBRIC_ROW_BASIS
from teatree.core.models.self_review import SelfReview
from teatree.core.models.self_review_blocks import FIND_OUT_WHY
from teatree.core.models.task_handoff import RESUME_ANSWER_PREFIX
from teatree.core.models.task_phase_disposition import queue_self_review_rework
from tests._git_repo import make_git_repo, run_git
from tests._owner_channel import assert_a_plain_card, tap_on_slack
from tests.factories import WorktreeFactory
from tests.teatree_core._self_review_helpers import (
    HELD_FINDINGS,
    author_ticket,
    completed_self_review,
    self_review_result,
)

_PLAN_ROW: dict[str, object] = {
    "severity": "major",
    "kind": "blocking",
    "basis": RUBRIC_ROW_BASIS,
    "summary": "Acceptance criterion #1 is graded FAIL. Criterion: the retry stops after three attempts.",
}
_DESCRIPTION_ROW: dict[str, object] = {
    **_PLAN_ROW,
    "basis": "description_row",
    "summary": "Acceptance criterion #2 is graded FAIL. Criterion: the MR description names the persisted change.",
}


def _fix_round(ticket: Ticket, held: Task) -> Task:
    session = Session.objects.create(ticket=ticket, agent_id="coding")
    task = Task.objects.create(ticket=ticket, session=session, phase="coding", parent_task=held)
    task.claim(claimed_by="coder")
    return task


def _already_fixed(verified_head: str) -> dict[str, object]:
    return {
        "summary": "the branch already holds the fix",
        "fix_record": {
            "already_fixed": {"verified_head": verified_head, "evidence": "the held findings read stale at this head"}
        },
    }


class TestAFixRoundThatLeavesTheHeldCommitAsksInsteadOfTestingItAgain(TestCase):
    def setUp(self) -> None:
        repo = make_git_repo(Path(self.enterContext(tempfile.TemporaryDirectory())) / "wt")
        self.repo = repo
        self.ticket = author_ticket()
        WorktreeFactory(ticket=self.ticket, extra={"worktree_path": str(repo)})
        self.held = completed_self_review(self.ticket, "hold", reviewed_sha=run_git(repo, "rev-parse", "HEAD"))
        self.enterContext(patch.object(Ticket, "has_shippable_diff", return_value=True))

    def test_no_test_or_review_is_queued_and_one_card_parks_the_ticket(self) -> None:
        fix_round = _fix_round(self.ticket, self.held)

        fix_round.complete()
        fix_round._apply_phase_transition()

        self.ticket.refresh_from_db()
        assert self.ticket.state == Ticket.State.TESTED
        assert not Task.objects.filter(ticket=self.ticket, phase__in=["testing", "reviewing"], pk__gt=fix_round.pk)
        [card] = DeferredQuestion.objects.all()
        assert card.parked_task == fix_round
        assert parked_question(self.ticket) == card
        assert_a_plain_card(card)

    def test_the_card_recommends_finding_the_cause_and_offers_splitting_only_for_size(self) -> None:
        _fix_round(self.ticket, self.held).complete()

        [card] = DeferredQuestion.objects.all()
        options = {option.label: option for option in QuestionCard.from_row(card.evidence, card.options_json).options}
        assert [label for label, option in options.items() if option.recommended] == [FIND_OUT_WHY]
        assert options[SMALLER_STEPS].description.startswith(SPLIT_ONLY_FOR_SIZE)

    def test_the_answer_continues_the_fix_round_with_the_answer_attached(self) -> None:
        fix_round = _fix_round(self.ticket, self.held)
        fix_round.complete()
        [card] = DeferredQuestion.objects.all()

        assert tap_on_slack(card, FIND_OUT_WHY)

        [continued] = Task.objects.filter(parent_task=fix_round)
        assert continued.phase == "coding"
        assert continued.execution_reason.startswith(RESUME_ANSWER_PREFIX)
        assert FIND_OUT_WHY in continued.execution_reason

    def test_the_answered_fix_round_does_not_repeat_the_work_or_the_question(self) -> None:
        fix_round = _fix_round(self.ticket, self.held)
        fix_round.complete()
        [card] = DeferredQuestion.objects.all()
        assert tap_on_slack(card, FIND_OUT_WHY)
        continued = fix_round.child_tasks.get()
        continued.claim(claimed_by="coder")

        continued.complete()
        continued._apply_phase_transition()

        self.ticket.refresh_from_db()
        assert self.ticket.state == Ticket.State.TESTED
        assert not Task.objects.filter(ticket=self.ticket, pk__gt=continued.pk).exists()
        assert list(DeferredQuestion.objects.all()) == [card]

    def test_the_other_option_continues_the_fix_round_with_a_smaller_scope(self) -> None:
        fix_round = _fix_round(self.ticket, self.held)
        fix_round.complete()
        [card] = DeferredQuestion.objects.all()

        assert tap_on_slack(card, SMALLER_STEPS)

        [continued] = Task.objects.filter(parent_task=fix_round)
        assert SMALLER_STEPS in continued.execution_reason

    def test_an_answer_given_on_one_ticket_is_asked_again_on_the_next_ticket(self) -> None:
        first = _fix_round(self.ticket, self.held)
        first.complete()
        [card] = DeferredQuestion.objects.all()
        assert tap_on_slack(card, FIND_OUT_WHY)
        repo = make_git_repo(Path(self.enterContext(tempfile.TemporaryDirectory())) / "wt")
        ticket = author_ticket(issue_url="https://github.com/souliane/teatree/issues/5077")
        WorktreeFactory(ticket=ticket, extra={"worktree_path": str(repo)})
        held = completed_self_review(ticket, "hold", reviewed_sha=run_git(repo, "rev-parse", "HEAD"))
        second = _fix_round(ticket, held)

        second.complete()

        asked = DeferredQuestion.objects.exclude(pk=card.pk).get()
        assert asked.is_pending
        assert parked_question(ticket) == asked
        assert not Task.objects.filter(ticket=ticket, pk__gt=second.pk).exists()

    def test_a_round_that_proves_the_branch_already_holds_the_fix_is_tested_again_and_asks_nothing(self) -> None:
        fix_round = _fix_round(self.ticket, self.held)

        record_result_envelope(fix_round, _already_fixed(run_git(self.repo, "rev-parse", "HEAD")))

        self.ticket.refresh_from_db()
        assert self.ticket.state == Ticket.State.CODED
        assert Task.objects.filter(ticket=self.ticket, phase="testing", status=Task.Status.PENDING).count() == 1
        assert not DeferredQuestion.objects.exists()

    def test_a_claim_naming_a_head_the_checkout_is_not_at_still_asks(self) -> None:
        fix_round = _fix_round(self.ticket, self.held)
        TaskAttempt.objects.create(task=fix_round, exit_code=0, result=_already_fixed("0" * 40))

        fix_round.complete()

        self.ticket.refresh_from_db()
        assert self.ticket.state == Ticket.State.TESTED
        [card] = DeferredQuestion.objects.all()
        assert card.parked_task == fix_round

    def test_a_fix_round_that_commits_is_tested_again_and_asks_nothing(self) -> None:
        fix_round = _fix_round(self.ticket, self.held)
        (self.repo / "fix.txt").write_text("fixed\n")
        run_git(self.repo, "add", "fix.txt")
        run_git(self.repo, "commit", "-m", "fix: address the finding")

        fix_round.complete()

        self.ticket.refresh_from_db()
        assert self.ticket.state == Ticket.State.CODED
        assert Task.objects.filter(ticket=self.ticket, phase="testing", status=Task.Status.PENDING).count() == 1
        assert not DeferredQuestion.objects.exists()


class TestAFixRoundHeldOnlyForTheDescription(TestCase):
    """Its answer is the description edit it recorded, which moves no head: the ticket is tested again, not asked."""

    def setUp(self) -> None:
        repo = make_git_repo(Path(self.enterContext(tempfile.TemporaryDirectory())) / "wt")
        self.ticket = author_ticket()
        WorktreeFactory(ticket=self.ticket, extra={"worktree_path": str(repo)})
        self.head = run_git(repo, "rev-parse", "HEAD")
        self.enterContext(patch.object(Ticket, "has_shippable_diff", return_value=True))

    def _edit(self, task: str, digest: str = "d") -> None:
        edit = {"pr": "https://github.com/souliane/teatree/pull/5076", "heads": [self.head], "at": ""}
        self.ticket.merge_extra(append_to_lists={"pr_description_edits": [{**edit, "digest": digest, "task": task}]})

    def _round_that_edited_the_description(self, *findings: dict[str, object], editor: str = "") -> Task:
        held = completed_self_review(self.ticket, "hold", findings=list(findings), reviewed_sha=self.head)
        fix_round = _fix_round(self.ticket, held)
        self._edit(editor or str(fix_round.pk))
        return fix_round

    def test_a_round_that_wrote_the_text_an_earlier_run_already_wrote_still_asks(self) -> None:
        self._edit("an-earlier-run")
        fix_round = self._round_that_edited_the_description(_DESCRIPTION_ROW)

        fix_round.complete()

        [card] = DeferredQuestion.objects.all()
        assert card.parked_task == fix_round

    def test_its_own_description_edit_answers_the_round_so_it_is_tested_again_and_asks_nothing(self) -> None:
        fix_round = self._round_that_edited_the_description(_DESCRIPTION_ROW)

        fix_round.complete()

        self.ticket.refresh_from_db()
        assert self.ticket.state == Ticket.State.CODED
        assert Task.objects.filter(ticket=self.ticket, phase="testing", status=Task.Status.PENDING).count() == 1
        assert not DeferredQuestion.objects.exists()

    def test_a_plan_row_about_the_code_still_asks_after_a_description_edit(self) -> None:
        fix_round = self._round_that_edited_the_description(_PLAN_ROW)

        fix_round.complete()

        [card] = DeferredQuestion.objects.all()
        assert card.parked_task == fix_round

    def test_an_edit_recorded_by_another_task_still_asks(self) -> None:
        fix_round = self._round_that_edited_the_description(_DESCRIPTION_ROW, editor="an-earlier-run")

        fix_round.complete()

        [card] = DeferredQuestion.objects.all()
        assert card.parked_task == fix_round

    def test_a_code_blocker_beside_the_description_one_still_asks(self) -> None:
        fix_round = self._round_that_edited_the_description(_DESCRIPTION_ROW, HELD_FINDINGS[0])

        fix_round.complete()

        [card] = DeferredQuestion.objects.all()
        assert card.parked_task == fix_round


class TestARoundWithoutACommitOnAHoldOfPlanRowsOnly(TestCase):
    """The card names the rows that hold, and each new review's round that ends without a commit asks again."""

    def setUp(self) -> None:
        repo = make_git_repo(Path(self.enterContext(tempfile.TemporaryDirectory())) / "wt")
        self.ticket = author_ticket()
        WorktreeFactory(ticket=self.ticket, extra={"worktree_path": str(repo)})
        self.head = run_git(repo, "rev-parse", "HEAD")
        self.enterContext(patch.object(Ticket, "has_shippable_diff", return_value=True))

    def _round_without_a_commit(self, *findings: dict[str, object]) -> Task:
        held = completed_self_review(self.ticket, "hold", findings=list(findings), reviewed_sha=self.head)
        fix_round = _fix_round(self.ticket, held)
        fix_round.complete()
        return fix_round

    def test_the_card_says_that_only_rows_of_the_plan_hold(self) -> None:
        self._round_without_a_commit(_PLAN_ROW)

        [card] = DeferredQuestion.objects.all()
        assert any("only on acceptance rows of the plan" in fact for fact in card.evidence["checked"])
        assert_a_plain_card(card)

    def test_a_new_review_holding_the_same_commit_reuses_the_answer_and_continues_its_own_round(self) -> None:
        self._round_without_a_commit(_PLAN_ROW)
        [card] = DeferredQuestion.objects.all()
        assert tap_on_slack(card, FIND_OUT_WHY)

        second = self._round_without_a_commit(_PLAN_ROW)

        [continued] = Task.objects.filter(parent_task=second)
        assert continued.phase == "coding"
        assert continued.status == Task.Status.PENDING
        assert FIND_OUT_WHY in continued.execution_reason
        assert not [question for question in DeferredQuestion.objects.all() if question.is_pending]


class TestAFixRoundOnATicketWithTwoRepos(TestCase):
    """The review held both repos' heads; a round that commits in either one moved the ticket."""

    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.translations = make_git_repo(root / "example-translations")
        self.frontend = make_git_repo(root / "example-client")
        self.ticket = author_ticket()
        for repo in (self.translations, self.frontend):
            WorktreeFactory(ticket=self.ticket, repo_path=repo.name, extra={"worktree_path": str(repo)})
        heads = {repo.name: run_git(repo, "rev-parse", "HEAD") for repo in (self.translations, self.frontend)}
        self.held = completed_self_review(self.ticket, "hold", reviewed_sha=heads[self.translations.name])
        self.held.attempts.update(
            result=self_review_result("hold", reviewed_sha=heads[self.translations.name], reviewed_heads=heads)
        )
        self.enterContext(patch.object(Ticket, "has_shippable_diff", return_value=True))

    def _hold_naming(self, heads: dict[str, str]) -> None:
        sha = run_git(self.translations, "rev-parse", "HEAD")
        self.held.attempts.update(result=self_review_result("hold", reviewed_sha=sha, reviewed_heads=heads))

    def _commit_in_the_second_repo(self) -> None:
        (self.frontend / "spec.ts").write_text("fixed\n")
        run_git(self.frontend, "add", "spec.ts")
        run_git(self.frontend, "commit", "-m", "fix: address the finding")

    def _assert_tested_again(self) -> None:
        self.ticket.refresh_from_db()
        assert self.ticket.state == Ticket.State.CODED
        assert Task.objects.filter(ticket=self.ticket, phase="testing", status=Task.Status.PENDING).count() == 1
        assert not DeferredQuestion.objects.exists()

    def test_a_commit_in_the_second_repo_is_tested_again_and_asks_nothing(self) -> None:
        fix_round = _fix_round(self.ticket, self.held)
        self._commit_in_the_second_repo()

        fix_round.complete()

        self._assert_tested_again()

    def test_a_commit_in_a_repo_the_review_named_no_head_for_is_tested_again(self) -> None:
        self._hold_naming({self.translations.name: run_git(self.translations, "rev-parse", "HEAD")})
        fix_round = _fix_round(self.ticket, self.held)
        self._commit_in_the_second_repo()

        fix_round.complete()

        self._assert_tested_again()

    def test_a_commit_after_a_review_that_named_no_head_per_repo_is_tested_again(self) -> None:
        self._hold_naming({})
        fix_round = _fix_round(self.ticket, self.held)
        self._commit_in_the_second_repo()

        fix_round.complete()

        self._assert_tested_again()

    def _assert_a_round_that_moved_nothing_asks(self, *, reviewed_sha: str, heads: dict[str, str]) -> None:
        self.held.attempts.update(result=self_review_result("hold", reviewed_sha=reviewed_sha, reviewed_heads=heads))
        fix_round = _fix_round(self.ticket, self.held)

        fix_round.complete()

        assert DeferredQuestion.objects.filter(parked_task=fix_round).count() == 1

    def test_a_round_that_moved_nothing_asks_when_the_review_recorded_no_head(self) -> None:
        self._assert_a_round_that_moved_nothing_asks(reviewed_sha="", heads={})

    def test_a_round_that_moved_nothing_asks_when_the_review_named_no_head_per_repo(self) -> None:
        self._assert_a_round_that_moved_nothing_asks(
            reviewed_sha=run_git(self.translations, "rev-parse", "HEAD"), heads={}
        )

    def test_a_round_that_moved_nothing_asks_when_the_review_named_one_repos_head(self) -> None:
        sha = run_git(self.translations, "rev-parse", "HEAD")
        self._assert_a_round_that_moved_nothing_asks(reviewed_sha=sha, heads={self.translations.name: sha})

    def test_a_round_with_no_queued_time_is_tested_again_rather_than_asked_about(self) -> None:
        self._hold_naming({})
        fix_round = _fix_round(self.ticket, self.held)
        Task.objects.filter(pk=fix_round.pk).update(created_at=None)
        fix_round.refresh_from_db()

        fix_round.complete()

        self._assert_tested_again()

    def test_a_round_that_moved_neither_repo_still_asks(self) -> None:
        fix_round = _fix_round(self.ticket, self.held)

        fix_round.complete()

        self.ticket.refresh_from_db()
        assert self.ticket.state == Ticket.State.TESTED
        [card] = DeferredQuestion.objects.all()
        assert card.parked_task == fix_round

    def test_a_commit_in_the_second_repo_retires_the_holds_pending_rework(self) -> None:
        rework = Task.objects.create(
            ticket=self.ticket, session=self.held.session, phase="coding", parent_task=self.held
        )
        continued = Task.objects.create(
            ticket=self.ticket, session=self.held.session, phase="coding", parent_task=rework
        )
        (self.frontend / "spec.ts").write_text("fixed\n")
        run_git(self.frontend, "add", "spec.ts")
        run_git(self.frontend, "commit", "-m", "fix: address the finding")

        review = SelfReview.of_task(self.held)
        assert review is not None

        queue_self_review_rework(self.ticket, review)

        rework.refresh_from_db()
        continued.refresh_from_db()
        assert rework.status == Task.Status.FAILED
        assert continued.status == Task.Status.FAILED

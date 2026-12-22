import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from django.db import connection
from django.test import TestCase
from django.utils import timezone

from teatree.core.answering.standing_order import PARKED_MARKER_PREFIX
from teatree.core.factory.parked_ticket_decision import RETIRE_ANSWER, TRY_AGAIN_ANSWER, listed_tasks
from teatree.core.factory.phase_task_mint import create_phase_task
from teatree.core.modelkit import checkout_tree
from teatree.core.modelkit.gate_registry import KEEP_CHECKOUT_WORK, get_resolver, register_resolver
from teatree.core.modelkit.question_card import CardOption, QuestionCard
from teatree.core.modelkit.task_failure_taxonomy import HALT_STAMP
from teatree.core.models import DeferredQuestion, PullRequest, Session, Task, TaskAttempt, TaskMintRefusedError, Ticket
from teatree.core.models.blocked_step import BlockedCause, BlockedStep, Parked, blocked, end_block, set_aside_cards
from teatree.core.models.blocked_work import CHASE_AFTER, blocked_work
from teatree.core.models.errors import InvalidTransitionError, NoPlanArtifactError
from teatree.core.models.question_actions import AGE_CEILING_RESOLVER
from teatree.core.question_heal import withdraw_healed
from teatree.loop.question_drain import drain_pending_questions
from teatree.loop.scanners.parked_ticket_question import ParkedTicketQuestionScanner
from tests._git_repo import make_git_repo, run_git
from tests._owner_channel import tap_on_slack
from tests.factories import WorktreeFactory
from tests.teatree_core._self_review_helpers import author_ticket

_SAVED_AS = "factory/rescue/wip/1-t1-0123456789ab"


class _Keeper:
    """The push of a checkout's work to the forge, the one boundary here: records each request, queues or not."""

    def __init__(self, *, queues: bool) -> None:
        self.requests: list[Task] = []
        self._queues = queues

    def __call__(self, task: Task, *, attempt: TaskAttempt | None) -> bool:
        assert attempt is None
        self.requests.append(task)
        return self._queues


@contextmanager
def keeping(keeper: _Keeper) -> Iterator[None]:
    registered = get_resolver(KEEP_CHECKOUT_WORK)
    register_resolver(KEEP_CHECKOUT_WORK, keeper)
    try:
        yield
    finally:
        register_resolver(KEEP_CHECKOUT_WORK, registered)


def _coding_task(ticket: Ticket) -> Task:
    session = Session.objects.create(ticket=ticket, agent_id="coder")
    return Task.objects.create(ticket=ticket, session=session, phase="coding", status=Task.Status.COMPLETED)


def _step(task: Task, cause: BlockedCause = BlockedCause.REPEATED_FAILURE) -> BlockedStep:
    return BlockedStep(
        cause=cause,
        subject="the same fix failing the same way",
        ask="The fix failed the same way again, so what approach should the next round take?",
        stuck="The same test fails after each fix round.",
        checked=("The test failed at three different heads.",),
        options=(
            CardOption("Smaller scope", "I continue with the smallest change that fixes the test.", recommended=True),
            CardOption("Another round", "I continue one more round with the failing test named."),
        ),
        task=task,
        occurrence=str(task.pk),
    )


def _card_checks(card: DeferredQuestion) -> tuple[str, ...]:
    return QuestionCard.from_row(card.evidence, card.options_json).checked


def _save_the_work(task: Task, sha: str) -> None:
    TaskAttempt.objects.create(task=task, kept_ref=_SAVED_AS, pushed_sha=sha)


class BlockedStateHasFourGuarantees(TestCase):
    def setUp(self) -> None:
        self.repo = make_git_repo(Path(self.enterContext(tempfile.TemporaryDirectory())) / "wt")
        self.head = run_git(self.repo, "rev-parse", "HEAD")
        self.ticket = author_ticket()
        WorktreeFactory(ticket=self.ticket, extra={"worktree_path": str(self.repo)})
        self.task = _coding_task(self.ticket)

    def _commit(self, name: str) -> str:
        (self.repo / name).write_text(f"{name}\n", encoding="utf-8")
        run_git(self.repo, "add", name)
        run_git(self.repo, "commit", "-q", "-m", f"edit {name}")
        return run_git(self.repo, "rev-parse", "HEAD")

    def _block(self, keeper: _Keeper) -> DeferredQuestion:
        with keeping(keeper), self.captureOnCommitCallbacks(execute=True):
            verdict = blocked(_step(self.task))
        assert isinstance(verdict, Parked)
        return verdict.question

    def test_the_block_has_an_owner_a_card_at_once_and_its_work_is_asked_onto_the_forge(self) -> None:
        keeper = _Keeper(queues=True)

        card = self._block(keeper)

        assert card.is_pending
        assert card.audience == DeferredQuestion.Audience.ADMIN_QUESTION
        assert keeper.requests == [self.task]
        silence = QuestionCard.from_row(card.evidence, card.options_json).if_unanswered
        assert "blocked-work list" in silence
        assert "parked" not in silence.casefold()
        with pytest.raises(TaskMintRefusedError, match="waits for an admin"):
            create_phase_task(self.ticket, phase="coding", agent_id="coder", reason="Another round")

    def test_the_list_says_what_blocks_since_when_what_ends_it_and_where_the_work_lives(self) -> None:
        self._block(_Keeper(queues=True))

        [unsaved] = blocked_work()
        unsaved_work = unsaved.work()
        _save_the_work(self.task, self.head)
        [saved] = blocked_work()

        assert unsaved.ticket == self.ticket
        assert unsaved.blocks == "The same test fails after each fix round."
        assert unsaved.unblocks == "an admin picks a new approach"
        assert "not read back" in unsaved_work
        assert saved.work() == "work saved on the forge"
        assert "blocked since" in saved.line()

    def test_the_chase_lists_the_blocked_ticket_and_asks_again_for_the_unsaved_work(self) -> None:
        self._block(_Keeper(queues=True))
        keeper = _Keeper(queues=True)

        self._scan(keeper)

        [list_card] = DeferredQuestion.objects.exclude(dedupe_marker__startswith="blocked:")
        card = QuestionCard.from_row(list_card.evidence, list_card.options_json)
        assert [option.label for option in card.options] == [TRY_AGAIN_ANSWER, RETIRE_ANSWER]
        assert any("The same test fails after each fix round" in fact for fact in card.checked)
        assert keeper.requests == [self.task]

    def _scan(self, keeper: _Keeper) -> None:
        with keeping(keeper):
            ParkedTicketQuestionScanner().scan()

    def _list_card(self) -> DeferredQuestion:
        [list_card] = DeferredQuestion.objects.exclude(dedupe_marker__startswith="blocked:")
        return list_card

    def test_try_them_again_answers_the_blocked_card_and_resumes_its_task(self) -> None:
        self._block(_Keeper(queues=False))
        self._scan(_Keeper(queues=False))
        assert tap_on_slack(self._list_card(), TRY_AGAIN_ANSWER)

        self._scan(_Keeper(queues=False))

        assert not blocked_work()
        assert Task.objects.filter(parent_task=self.task).exists()

    def test_retire_waits_for_the_saved_copy_then_retires_and_closes_the_blocked_card(self) -> None:
        self._block(_Keeper(queues=True))
        self._scan(_Keeper(queues=True))
        assert tap_on_slack(self._list_card(), RETIRE_ANSWER)

        self._scan(_Keeper(queues=True))
        self.ticket.refresh_from_db()
        assert self.ticket.state != Ticket.State.IGNORED

        _save_the_work(self.task, self.head)
        self._scan(_Keeper(queues=True))

        self.ticket.refresh_from_db()
        assert self.ticket.state == Ticket.State.IGNORED
        assert not blocked_work()

    def _retire_answered(self, keeper: _Keeper) -> None:
        self._block(keeper)
        self._scan(keeper)
        assert tap_on_slack(self._list_card(), RETIRE_ANSWER)

    def _is_retired(self) -> bool:
        self.ticket.refresh_from_db()
        return self.ticket.state == Ticket.State.IGNORED

    def test_a_keeper_that_queues_nothing_never_lets_a_retire_through_over_work_only_in_the_checkout(self) -> None:
        keeper = _Keeper(queues=False)
        self._retire_answered(keeper)

        self._scan(keeper)
        self._scan(keeper)

        assert not self._is_retired()
        assert [item.ticket for item in blocked_work()] == [self.ticket]

    def test_a_saved_copy_older_than_a_new_commit_does_not_cover_the_new_commit(self) -> None:
        keeper = _Keeper(queues=True)
        self._retire_answered(keeper)
        _save_the_work(self.task, self.head)
        self._commit("later.txt")

        self._scan(keeper)

        assert not self._is_retired()

    def test_a_head_already_under_a_remote_ref_is_retired_without_asking_for_a_copy(self) -> None:
        run_git(self.repo, "update-ref", "refs/remotes/origin/feature", self.head)
        keeper = _Keeper(queues=True)
        self._retire_answered(keeper)
        asked_before = len(keeper.requests)

        self._scan(keeper)

        assert self._is_retired()
        assert len(keeper.requests) == asked_before

    def test_a_ticket_whose_block_ended_leaves_the_list(self) -> None:
        card = self._block(_Keeper(queues=False))

        end_block([card], "the cause was fixed", resolver_id="test")

        assert listed_tasks() == []

    def _backdate_the_dismissal(self, card: DeferredQuestion) -> None:
        DeferredQuestion.objects.filter(pk=card.pk).update(
            dismissed_at=timezone.now() - CHASE_AFTER - timedelta(minutes=1)
        )

    def _close_all_pull_requests(self) -> None:
        PullRequest.objects.create(
            ticket=self.ticket, url="https://github.com/acme/repo/pull/7", repo="acme/repo", iid="7", state="merged"
        )

    def _close(self, card: DeferredQuestion, how: str) -> None:
        if how == "admin":
            DeferredQuestion.consume(card.pk, dismissed_reason="not now")
        elif how == "age ceiling":
            card.mark_stale("unanswered through 3 escalations", resolver_id=AGE_CEILING_RESOLVER)
        elif how == "heal":
            card.mark_stale("the failure healed", resolver_id="phase_wedge_healed")
        elif how == "subject finished":
            self._close_all_pull_requests()
            withdraw_healed([card])
        else:
            self._close_all_pull_requests()
            assert drain_pending_questions([card]).drained == 1
        card.refresh_from_db()
        assert card.dismissed_at is not None

    def test_a_closed_card_keeps_its_ticket_on_the_one_list_card_however_it_was_closed(self) -> None:
        for how in ("admin", "age ceiling", "heal", "subject finished", "all pull requests merged"):
            with self.subTest(closed_by=how):
                DeferredQuestion.objects.all().delete()
                PullRequest.objects.all().delete()
                self.ticket.refresh_from_db()
                assert self.ticket.state == Ticket.State.TESTED
                card = self._block(_Keeper(queues=False))

                self._close(card, how)
                self._scan(_Keeper(queues=False))

                assert [task.ticket_id for task in listed_tasks()] == [self.ticket.pk]
                assert set_aside_cards().get() == card
                [list_card] = DeferredQuestion.objects.exclude(dedupe_marker=card.dedupe_marker)
                assert list_card.is_pending
                assert DeferredQuestion.objects.filter(dedupe_marker=card.dedupe_marker).count() == 1

    def test_every_dismissed_ticket_rides_one_list_card_a_day_and_none_is_posted_again_by_itself(self) -> None:
        cards = [self._block(_Keeper(queues=False))]
        for number in (2, 3):
            ticket = author_ticket(issue_url=f"https://github.com/souliane/teatree/issues/50{number}")
            with keeping(_Keeper(queues=False)):
                verdict = blocked(_step(_coding_task(ticket)))
            assert isinstance(verdict, Parked)
            cards.append(verdict.question)
        for card in cards:
            DeferredQuestion.consume(card.pk, dismissed_reason="not now")

        self._scan(_Keeper(queues=False))
        [list_card] = DeferredQuestion.objects.exclude(dedupe_marker__startswith="blocked:")
        assert len(listed_tasks()) == len(cards)
        DeferredQuestion.consume(list_card.pk, dismissed_reason="not now")
        self._scan(_Keeper(queues=False))
        assert DeferredQuestion.objects.exclude(dedupe_marker__startswith="blocked:").count() == 1

        DeferredQuestion.objects.filter(pk=list_card.pk).update(
            dismissed_at=timezone.now() - CHASE_AFTER - timedelta(minutes=1)
        )
        self._scan(_Keeper(queues=False))

        [dismissed, again] = DeferredQuestion.objects.exclude(dedupe_marker__startswith="blocked:").order_by("pk")
        assert (dismissed.pk, again.is_pending) == (list_card.pk, True)
        assert len(_card_checks(again)) >= len(cards)
        assert DeferredQuestion.objects.filter(dedupe_marker__startswith="blocked:").count() == len(cards)

    def test_a_ticket_whose_block_ended_or_that_ran_another_task_leaves_the_list(self) -> None:
        ended = self._block(_Keeper(queues=False))
        end_block([ended], "the cause was fixed", resolver_id="test")
        assert listed_tasks() == []

        other = author_ticket(issue_url="https://github.com/souliane/teatree/issues/599")
        with keeping(_Keeper(queues=False)):
            verdict = blocked(_step(_coding_task(other)))
        assert isinstance(verdict, Parked)
        DeferredQuestion.consume(verdict.question.pk, dismissed_reason="not now")
        assert [task.ticket_id for task in listed_tasks()] == [other.pk]

        _coding_task(other)

        assert listed_tasks() == []

    def test_try_again_on_a_dismissed_card_only_the_admin_may_answer_raises_it_for_him_and_starts_nothing(self) -> None:
        with keeping(_Keeper(queues=False)):
            verdict = blocked(_step(self.task, BlockedCause.MISSING_CAPABILITY))
        assert isinstance(verdict, Parked)
        card = verdict.question
        DeferredQuestion.consume(card.pk, dismissed_reason="not now")
        self._scan(_Keeper(queues=False))
        assert tap_on_slack(self._list_card(), TRY_AGAIN_ANSWER)

        self._scan(_Keeper(queues=False))

        [fresh] = DeferredQuestion.objects.filter(dedupe_marker=card.dedupe_marker, dismissed_at__isnull=True)
        assert fresh.pk != card.pk
        assert set_aside_cards().get() == fresh
        assert not Task.objects.filter(ticket=self.ticket, phase="debugging").exists()
        with keeping(_Keeper(queues=False)):
            again = blocked(_step(self.task, BlockedCause.MISSING_CAPABILITY))
        assert isinstance(again, Parked)
        assert (again.question, again.raised) == (fresh, False)

    def _list_cards(self) -> list[DeferredQuestion]:
        return list(DeferredQuestion.objects.filter(dedupe_marker__startswith=PARKED_MARKER_PREFIX).order_by("pk"))

    def _ask_try_again_and_apply(self) -> None:
        self._scan(_Keeper(queues=False))
        assert tap_on_slack(self._list_cards()[-1], TRY_AGAIN_ANSWER)
        self._scan(_Keeper(queues=False))

    def _the_next_list_card_says(self, why: str) -> None:
        listed = DeferredQuestion.objects.filter(dedupe_marker__startswith=PARKED_MARKER_PREFIX)
        listed.filter(answered_at__isnull=False).update(answered_at=timezone.now() - CHASE_AFTER - timedelta(minutes=1))
        listed.release_markers()
        self._scan(_Keeper(queues=False))
        newest = self._list_cards()[-1]
        assert newest.is_pending
        assert any(f"a fresh start was refused: {why} for 1" in fact for fact in _card_checks(newest))

    def test_a_refused_investigation_leaves_the_ticket_listed_with_its_card_and_says_why(self) -> None:
        for refusal, why in (
            (NoPlanArtifactError("no plan"), "no plan is recorded"),
            (InvalidTransitionError("no transition"), "its state allows no new task"),
            (TaskMintRefusedError("refused"), "a new task is refused"),
        ):
            with self.subTest(refusal=type(refusal).__name__):
                DeferredQuestion.objects.all().delete()
                card = self._block(_Keeper(queues=False))
                DeferredQuestion.consume(card.pk, dismissed_reason="not now")

                with patch.object(Ticket, "schedule_implementing", side_effect=refusal):
                    self._ask_try_again_and_apply()

                assert set_aside_cards().get() == card
                assert [task.ticket_id for task in listed_tasks()] == [self.ticket.pk]
                assert not Task.objects.filter(ticket=self.ticket, phase="debugging").exists()
                assert blocked_work()[0].refused == why
                self._the_next_list_card_says(why)

    def test_a_refused_resume_leaves_the_ticket_listed_with_a_card_and_says_why(self) -> None:
        for refusal, why in (
            (TaskMintRefusedError("refused"), "no task was started"),
            (NoPlanArtifactError("no plan"), "no task was started"),
            (InvalidTransitionError("no transition"), "its state allows no new task"),
        ):
            with self.subTest(refusal=type(refusal).__name__):
                DeferredQuestion.objects.all().delete()
                card = self._block(_Keeper(queues=False))

                with patch("teatree.core.models.answer_resumes.schedule_resume", side_effect=refusal):
                    self._ask_try_again_and_apply()

                [kept] = set_aside_cards()
                assert kept.is_pending
                assert not Task.objects.filter(parent_task=self.task).exists()
                assert [task.ticket_id for task in listed_tasks()] == [self.ticket.pk]
                assert blocked_work()[0].refused == why
                self._the_next_list_card_says(why)
                assert (kept.pk != card.pk) is (why == "no task was started")

    def test_one_try_again_tap_raises_at_most_one_card_only_the_admin_may_settle(self) -> None:
        cards = []
        for number in (1, 2):
            ticket = author_ticket(issue_url=f"https://github.com/souliane/teatree/issues/60{number}")
            with keeping(_Keeper(queues=False)):
                verdict = blocked(_step(_coding_task(ticket), BlockedCause.MISSING_CAPABILITY))
            assert isinstance(verdict, Parked)
            cards.append(verdict.question)
            DeferredQuestion.consume(verdict.question.pk, dismissed_reason="not now")

        self._ask_try_again_and_apply()

        raised = DeferredQuestion.objects.filter(dedupe_marker__startswith="blocked:", dismissed_at__isnull=True)
        assert raised.count() == 1
        assert len(listed_tasks()) == len(cards)

    def test_try_again_on_a_dismissed_card_an_agent_may_settle_ends_the_block_and_investigates(self) -> None:
        card = self._block(_Keeper(queues=False))
        DeferredQuestion.consume(card.pk, dismissed_reason="not now")
        self._scan(_Keeper(queues=False))
        assert tap_on_slack(self._list_card(), TRY_AGAIN_ANSWER)

        self._scan(_Keeper(queues=False))

        assert not set_aside_cards().exists()
        assert Task.objects.filter(ticket=self.ticket, phase="debugging").exists()

    def test_an_untracked_file_beside_a_pushed_head_is_not_saved_until_a_copy_holds_that_tree(self) -> None:
        run_git(self.repo, "update-ref", "refs/remotes/origin/feature", self.head)
        keeper = _Keeper(queues=True)
        self._retire_answered(keeper)
        (self.repo / "notes.txt").write_text("not committed\n", encoding="utf-8")

        self._scan(keeper)
        assert not self._is_retired()

        tree = checkout_tree.working_tree(self.repo, self.head)
        snapshot = run_git(self.repo, "commit-tree", tree, "-p", self.head, "-m", "snapshot")
        _save_the_work(self.task, snapshot)
        self._scan(keeper)
        assert self._is_retired()

    def test_a_copy_of_an_earlier_tree_does_not_cover_a_file_changed_since(self) -> None:
        run_git(self.repo, "update-ref", "refs/remotes/origin/feature", self.head)
        keeper = _Keeper(queues=True)
        self._retire_answered(keeper)
        (self.repo / "notes.txt").write_text("first\n", encoding="utf-8")
        tree = checkout_tree.working_tree(self.repo, self.head)
        _save_the_work(self.task, run_git(self.repo, "commit-tree", tree, "-p", self.head, "-m", "snapshot"))
        (self.repo / "notes.txt").write_text("second\n", encoding="utf-8")

        self._scan(keeper)

        assert not self._is_retired()

    def test_the_retire_is_rechecked_inside_the_lock_and_probes_git_outside_any_transaction(self) -> None:
        keeper = _Keeper(queues=True)
        self._retire_answered(keeper)
        depths: list[int] = []
        baseline = len(connection.savepoint_ids)

        def probe(ticket: Ticket) -> bool:
            depths.append(len(connection.savepoint_ids))
            end_block(set_aside_cards(), "the block was lifted while the probe ran", resolver_id="test")
            return True

        with patch("teatree.core.factory.parked_ticket_decision.retire_may_proceed", side_effect=probe):
            self._scan(keeper)

        assert depths == [baseline]
        assert not self._is_retired()

    def test_a_ticket_whose_card_only_the_admin_may_answer_is_listed_and_try_again_leaves_it_to_him(self) -> None:
        with keeping(_Keeper(queues=False)):
            verdict = blocked(_step(self.task, BlockedCause.MISSING_CAPABILITY))
        assert isinstance(verdict, Parked)
        self._scan(_Keeper(queues=False))
        assert tap_on_slack(self._list_card(), TRY_AGAIN_ANSWER)

        self._scan(_Keeper(queues=False))

        assert [item.needs_own_answer for item in blocked_work()] == [True]
        assert [task.ticket_id for task in listed_tasks()] == [self.ticket.pk]
        verdict.question.refresh_from_db()
        assert verdict.question.is_pending


class TestTryThemAgainStartsATaskForATicketWithNoCard(TestCase):
    def _aged_halted(self) -> tuple[Ticket, Task]:
        ticket = Ticket.objects.create(
            issue_url="https://example.com/issues/77", state=Ticket.State.WORK_STARTED, overlay="test"
        )
        task = Task.objects.create(
            ticket=ticket,
            session=Session.objects.create(overlay="test", ticket=ticket),
            status=Task.Status.FAILED,
            execution_reason=HALT_STAMP,
        )
        Task.objects.filter(pk=task.pk).update(created_at=timezone.now() - timedelta(days=15))
        return ticket, task

    def test_an_aged_halted_ticket_gets_an_investigation_and_the_list_is_not_raised_again_at_once(self) -> None:
        ticket, _ = self._aged_halted()
        scanner = ParkedTicketQuestionScanner()
        scanner.scan()
        [list_card] = DeferredQuestion.objects.all()
        assert tap_on_slack(list_card, TRY_AGAIN_ANSWER)

        scanner.scan()

        assert ticket.tasks.filter(status=Task.Status.PENDING).exists()
        assert not DeferredQuestion.owner_pending().exists()

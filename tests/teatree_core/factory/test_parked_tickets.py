from datetime import timedelta

import pytest
from django.test import TestCase
from django.utils import timezone

from teatree.core.factory.operational_health import collect_signals
from teatree.core.factory.parked_ticket_decision import (
    RETIRE_ANSWER,
    TRY_AGAIN_ANSWER,
    apply_retire_answers,
    apply_try_again_answers,
    ask_owner_about_parked,
)
from teatree.core.factory.parked_tickets import aged_parked_tasks, silent_freeze_tasks
from teatree.core.modelkit.question_card import QuestionCard
from teatree.core.modelkit.task_failure_taxonomy import HALT_STAMP, FailureKind
from teatree.core.models import PullRequest, Session, Task, Ticket
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.known_issue import KnownIssue
from tests._card_options import check_offered_choices
from tests._rearmed_review import refused_review_at_pushed_head, review_failed_before_running
from tests.factories import record_test_plan


class ParkedTicketSelectionTest(TestCase):
    def _failed(self, *, reason: str = "", kind: str = "", age_days: int = 15) -> Task:
        ticket = Ticket.objects.create(
            issue_url=f"https://example.com/issues/{Ticket.objects.count() + 1}", state=Ticket.State.WORK_STARTED
        )
        session = Session.objects.create(overlay="test", ticket=ticket)
        task = Task.objects.create(
            ticket=ticket, session=session, status=Task.Status.FAILED, execution_reason=reason, failure_kind=kind
        )
        Task.objects.filter(pk=task.pk).update(created_at=timezone.now() - timedelta(days=age_days))
        task.refresh_from_db()
        return task

    def test_halted_and_cancelled_are_parked(self) -> None:
        halted = self._failed(reason=HALT_STAMP)
        cancelled = self._failed(kind=FailureKind.CANCELLED)
        silent = self._failed()
        assert {task.pk for task in aged_parked_tasks()} == {halted.pk, cancelled.pk}
        assert [task.pk for task in silent_freeze_tasks()] == [silent.pk]

    def test_newer_task_and_recent_park_do_not_qualify(self) -> None:
        superseded = self._failed(reason=HALT_STAMP)
        self._failed(reason=HALT_STAMP, age_days=1)
        Task.objects.create(ticket=superseded.ticket, session=superseded.session, status=Task.Status.PENDING)
        assert aged_parked_tasks() == []

    def test_a_ticket_in_review_is_not_parked(self) -> None:
        task = self._failed(reason=HALT_STAMP)
        Ticket.objects.filter(pk=task.ticket_id).update(state=Ticket.State.REVIEW_REQUESTED)
        assert aged_parked_tasks() == []

    def test_a_ticket_with_an_open_pull_request_is_not_parked(self) -> None:
        task = self._failed(reason=HALT_STAMP)
        PullRequest.objects.create(ticket=task.ticket, url="https://example.com/pull/1", repo="o/r", iid="1")
        assert aged_parked_tasks() == []

    def test_a_failed_ticket_in_review_stays_a_silent_freeze(self) -> None:
        task = self._failed()
        Ticket.objects.filter(pk=task.ticket_id).update(state=Ticket.State.REVIEW_REQUESTED)
        assert [row.pk for row in silent_freeze_tasks()] == [task.pk]

    def test_a_failed_review_a_push_re_armed_is_a_silent_freeze_and_one_that_never_ran_is_not(self) -> None:
        owed = refused_review_at_pushed_head()
        review_failed_before_running(pr_number=2)
        assert [row.pk for row in silent_freeze_tasks()] == [owed.pk]

    def test_a_ticket_whose_pull_request_closed_is_parked_again(self) -> None:
        task = self._failed(reason=HALT_STAMP)
        PullRequest.objects.create(
            ticket=task.ticket, url="https://example.com/pull/1", repo="o/r", iid="1", state=PullRequest.State.CLOSED
        )
        assert [row.pk for row in aged_parked_tasks()] == [task.pk]

    def test_synthetic_ticket_is_not_deliverable_work(self) -> None:
        task = self._failed(reason=HALT_STAMP)
        Ticket.objects.filter(pk=task.ticket_id).update(issue_url="loop://test")
        assert aged_parked_tasks() == []

    def _parked_signals(self) -> list[str]:
        return [row.summary for row in collect_signals().signals if row.kind == "parked_tickets"]

    def test_aged_parks_raise_one_owner_decision_signal(self) -> None:
        self._failed(reason=HALT_STAMP)
        self._failed(kind=FailureKind.CANCELLED)
        (signal,) = [row for row in collect_signals().signals if row.fingerprint == "parked-tickets-await-owner"]
        assert signal.severity == KnownIssue.Severity.WARNING
        assert signal.summary.startswith("2 tickets have ")
        assert "set aside by a blocked step or a failed newest task over 14 days old" in signal.summary
        assert "the owner is chased until each is fixed or retired" in signal.summary

    def test_the_owner_decision_signal_is_gone_once_no_ticket_is_parked(self) -> None:
        task = self._failed(reason=HALT_STAMP)
        assert self._parked_signals()
        Ticket.objects.filter(pk=task.ticket_id).update(state=Ticket.State.IGNORED)
        assert self._parked_signals() == []

    def test_each_emitted_choice_restarts_or_retires_the_listed_ticket(self) -> None:
        task = self._failed(reason=HALT_STAMP)
        ticket = task.ticket
        record_test_plan(ticket)
        listed = aged_parked_tasks()
        card = ask_owner_about_parked(listed)
        assert card is not None

        def check(label: str) -> None:
            assert card.apply_answer(label, resolved_via=DeferredQuestion.ResolvedVia.SLACK)
            if label == TRY_AGAIN_ANSWER:
                assert apply_try_again_answers() == 1
                assert ticket.tasks.filter(phase="debugging", status=Task.Status.PENDING).exists()
                assert apply_try_again_answers() == 0
            elif label == RETIRE_ANSWER:
                assert apply_retire_answers(listed) == 1
                ticket.refresh_from_db()
                assert ticket.state == Ticket.State.IGNORED
                assert apply_retire_answers(listed) == 0
            else:
                pytest.fail(f"No blocked work outcome for {label}")

        check_offered_choices(card, check)

    def test_a_try_again_answer_given_outside_slack_leaves_the_signal(self) -> None:
        for channel in (DeferredQuestion.ResolvedVia.LOCAL, DeferredQuestion.ResolvedVia.AGENT):
            with self.subTest(channel=channel):
                DeferredQuestion.objects.all().delete()
                Task.objects.all().delete()
                self._failed(reason=HALT_STAMP)
                ask_owner_about_parked(aged_parked_tasks())
                DeferredQuestion.objects.update(
                    answered_at=timezone.now(), answer_text=TRY_AGAIN_ANSWER, resolved_via=channel
                )
                assert self._parked_signals()

    def test_an_answer_on_the_list_leaves_every_listed_ticket_chased_until_it_is_fixed_or_retired(self) -> None:
        self._failed(reason=HALT_STAMP)
        ask_owner_about_parked(aged_parked_tasks())
        DeferredQuestion.objects.update(
            answered_at=timezone.now(), answer_text=TRY_AGAIN_ANSWER, resolved_via=DeferredQuestion.ResolvedVia.SLACK
        )

        (summary,) = self._parked_signals()

        assert summary.startswith("1 ticket has ")


class PersistedParkedCardRepairTest(ParkedTicketSelectionTest):
    def test_original_producer_repairs_the_same_pending_card_once_and_keeps_its_history(self) -> None:
        task = self._failed(reason=HALT_STAMP)
        task.ticket.overlay = "test"
        task.ticket.save(update_fields=["overlay"])
        card = ask_owner_about_parked([task])
        original = dict(card.evidence)
        malformed = {
            **original,
            "checked": ["An old finding " + "x" * 210 + "…"],
            "exhibit": "",
            "composed_question": card.question,
        }
        DeferredQuestion.objects.filter(pk=card.pk).update(evidence=malformed, composed_at=timezone.now())
        card.audits.create(action="escalated", note="Still waiting for its owner.")
        repaired = ask_owner_about_parked([task])
        assert repaired.pk == card.pk
        repaired.refresh_from_db()
        assert repaired.evidence["checked"] == original["checked"]
        assert QuestionCard.from_row(repaired.evidence, repaired.options_json).problems(repaired.question) == []
        assert repaired.composed_at is None
        assert "composed_question" not in repaired.evidence
        assert repaired.is_pending
        assert repaired.dedupe_marker == card.dedupe_marker
        assert list(repaired.audits.order_by("pk").values_list("action", flat=True)) == ["escalated", "facts_refreshed"]
        assert ask_owner_about_parked([task]).pk == card.pk
        assert repaired.audits.count() == 2

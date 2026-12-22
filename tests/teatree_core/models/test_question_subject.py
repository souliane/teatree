"""An owner question whose subject has already finished is never asked."""

from unittest.mock import MagicMock

from django.test import TestCase

from teatree.core.answering.question_dismissal import dismiss_each
from teatree.core.models import PullRequest, Session, Task, Ticket
from teatree.core.models.deferred_question import DeferredQuestion, DeferredQuestionAudit
from teatree.core.models.question_subject import blocks_a_merge, finished_subject_reason
from teatree.core.notify_question_drains import drain_unmirrored_deferred_questions
from teatree.core.question_heal import live_owner_questions
from tests._owner_channel import OWNER_DECISION


def _task_on(state: str) -> Task:
    ticket = Ticket.objects.create(role=Ticket.Role.AUTHOR, state=state)
    session = Session.objects.create(ticket=ticket, agent_id="coding")
    return Task.objects.create(ticket=ticket, session=session, phase="coding", status=Task.Status.COMPLETED)


def _pull_request(ticket: Ticket, *, state: str, iid: str) -> None:
    PullRequest.objects.create(
        ticket=ticket, url=f"https://github.com/acme/repo/pull/{iid}", repo="acme/repo", iid=iid, state=state
    )


class TestRecordTimeSubjectCheck(TestCase):
    def test_owner_question_on_merged_ticket_is_recorded_dismissed_and_never_mirrored(self) -> None:
        question = DeferredQuestion.record(
            "May I post the review request?", parked_task=_task_on(Ticket.State.MERGED), **OWNER_DECISION
        )
        backend = MagicMock()

        mirrored = drain_unmirrored_deferred_questions(user_id="U_ME", backend=backend)

        question.refresh_from_db()
        assert question.status == DeferredQuestion.STATUS_DISMISSED
        assert question.resolved_via == DeferredQuestion.ResolvedVia.STALE
        assert DeferredQuestionAudit.objects.get(question=question).resolver_id == "record_subject_settled"
        assert mirrored == (0, 0)
        backend.post_message.assert_not_called()

    def test_owner_question_on_pr_opened_ticket_stays_pending(self) -> None:
        task = _task_on(Ticket.State.PR_OPENED)
        _pull_request(task.ticket, state=PullRequest.State.OPEN, iid="1")

        question = DeferredQuestion.record("May I post the review request?", parked_task=task, **OWNER_DECISION)

        question.refresh_from_db()
        assert question.status == DeferredQuestion.STATUS_PENDING

    def test_internal_question_on_merged_ticket_is_left_to_the_sweep(self) -> None:
        question = DeferredQuestion.record("Why did the lane stop?", parked_task=_task_on(Ticket.State.MERGED))

        question.refresh_from_db()
        assert question.status == DeferredQuestion.STATUS_PENDING


class TestTheSameQuestionAskedAgainAfterItsSubjectFinished(TestCase):
    """A card withdrawn because its own subject finished decided nothing, so it never holds the next asker back."""

    _QUESTION = "May I post the review request?"
    _MARKER = "architecture:same-words"

    def _withdrawn(self) -> tuple[DeferredQuestion, Task]:
        task = _task_on(Ticket.State.MERGED)
        row = DeferredQuestion.record(self._QUESTION, parked_task=task, dedupe_marker=self._MARKER, **OWNER_DECISION)
        assert row.status == DeferredQuestion.STATUS_DISMISSED
        return row, task

    def test_asked_with_no_subject_it_is_a_new_card_that_waits_for_the_owner(self) -> None:
        withdrawn, _task = self._withdrawn()

        again = DeferredQuestion.record(self._QUESTION, dedupe_marker=self._MARKER, **OWNER_DECISION)

        assert again.pk != withdrawn.pk
        assert again.is_pending

    def test_asked_on_a_live_subject_it_is_a_new_card_that_waits_for_the_owner(self) -> None:
        withdrawn, _task = self._withdrawn()

        again = DeferredQuestion.record(
            self._QUESTION, parked_task=_task_on(Ticket.State.CODED), dedupe_marker=self._MARKER, **OWNER_DECISION
        )

        assert again.pk != withdrawn.pk
        assert again.is_pending

    def test_asked_on_the_same_finished_subject_it_stays_the_one_withdrawn_card(self) -> None:
        withdrawn, task = self._withdrawn()

        again = DeferredQuestion.record(self._QUESTION, parked_task=task, dedupe_marker=self._MARKER, **OWNER_DECISION)

        assert again.pk == withdrawn.pk
        assert DeferredQuestion.objects.count() == 1

    def test_a_card_the_owner_dismissed_still_holds_the_same_words(self) -> None:
        dismissed = DeferredQuestion.record(self._QUESTION, dedupe_marker=self._MARKER, **OWNER_DECISION)
        dismissed.mark_stale("not a question for me")

        again = DeferredQuestion.record(self._QUESTION, dedupe_marker=self._MARKER, **OWNER_DECISION)

        assert again.pk == dismissed.pk

    def test_a_card_the_coordinator_dismissed_on_the_owners_word_holds_the_same_words(self) -> None:
        card = DeferredQuestion.record(self._QUESTION, dedupe_marker=self._MARKER, **OWNER_DECISION)
        dismiss_each(
            [card.pk], reason="the owner dismissed it", resolver_id="coordinator", direct_owner=True, dispatched=False
        )

        again = DeferredQuestion.record(self._QUESTION, dedupe_marker=self._MARKER, **OWNER_DECISION)

        assert again.pk == card.pk
        assert not again.is_pending


class TestFinishedSubjectReason(TestCase):
    def test_retro_recorded_counts_as_finished(self) -> None:
        question = DeferredQuestion.record("q", parked_task=_task_on(Ticket.State.RETRO_RECORDED))

        assert finished_subject_reason(question) == "the subject ticket is retro_recorded"

    def test_every_pr_settled_counts_as_finished(self) -> None:
        task = _task_on(Ticket.State.PR_OPENED)
        _pull_request(task.ticket, state=PullRequest.State.MERGED, iid="1")
        _pull_request(task.ticket, state=PullRequest.State.CLOSED, iid="2")

        question = DeferredQuestion.record("q", task_session=task.session)

        assert finished_subject_reason(question) == "every pull request of the subject is merged or closed"

    def test_one_live_pr_keeps_the_subject_open(self) -> None:
        task = _task_on(Ticket.State.PR_OPENED)
        _pull_request(task.ticket, state=PullRequest.State.MERGED, iid="1")
        _pull_request(task.ticket, state=PullRequest.State.REVIEW_REQUESTED, iid="2")

        assert finished_subject_reason(DeferredQuestion.record("q", parked_task=task)) is None

    def test_a_subject_with_no_pull_request_is_not_finished(self) -> None:
        question = DeferredQuestion.record("q", parked_task=_task_on(Ticket.State.PR_OPENED))

        assert finished_subject_reason(question) is None

    def test_a_question_with_no_subject_has_no_reason(self) -> None:
        assert finished_subject_reason(DeferredQuestion.record("q", session_id="harness-uuid")) is None


class TestBlocksAMerge(TestCase):
    def test_a_live_pull_request_on_the_subject_blocks_a_merge(self) -> None:
        task = _task_on(Ticket.State.PR_OPENED)
        _pull_request(task.ticket, state=PullRequest.State.MERGED, iid="1")
        _pull_request(task.ticket, state=PullRequest.State.REVIEW_REQUESTED, iid="2")

        assert blocks_a_merge(DeferredQuestion.record("q", parked_task=task)) is True

    def test_a_settled_or_missing_pull_request_blocks_nothing(self) -> None:
        settled = _task_on(Ticket.State.PR_OPENED)
        _pull_request(settled.ticket, state=PullRequest.State.CLOSED, iid="1")

        assert blocks_a_merge(DeferredQuestion.record("q", parked_task=settled)) is False
        assert blocks_a_merge(DeferredQuestion.record("q", parked_task=_task_on(Ticket.State.CODED))) is False

    def test_a_question_with_no_subject_ticket_blocks_nothing(self) -> None:
        assert blocks_a_merge(DeferredQuestion.record("q", session_id="harness-uuid")) is False


def _held_ticket() -> Ticket:
    hold = {
        "reason": "branch 5346-work",
        "skipped": "no diff",
        "held_at": "2026-11-19T00:00:00+00:00",
        "checked_at": "",
    }
    return Ticket.objects.create(
        role=Ticket.Role.AUTHOR,
        state=Ticket.State.SELF_REVIEWED,
        extra={"shipping_hold": {**hold, "unshipped": hold["reason"]}},
    )


def _pending_owner_card(marker: str, **evidence: object) -> DeferredQuestion:
    return DeferredQuestion.objects.create(
        question="Should I open the merge request for this reviewed ticket that is still held?",
        dedupe_marker=marker,
        audience=DeferredQuestion.Audience.ADMIN_QUESTION,
        evidence=evidence,
    )


class TestHeldReviewCards(TestCase):
    def test_a_pending_per_ticket_hold_card_is_withdrawn_by_the_subject_resolver(self) -> None:
        ticket = _held_ticket()
        legacy = _pending_owner_card(f"held-review:{ticket.pk}:{ticket.extra['shipping_hold']['held_at']}")

        live_owner_questions()

        legacy.refresh_from_db()
        assert legacy.status == DeferredQuestion.STATUS_DISMISSED
        assert DeferredQuestionAudit.objects.get(question=legacy).resolver_id == "subject_terminal"

    def test_the_card_for_every_hold_stays_while_one_of_its_tickets_is_held_and_goes_once_none_is(self) -> None:
        kept, retired = _held_ticket(), _held_ticket()
        holds = [{"pk": ticket.pk, "held_at": "2026-11-19T00:00:00+00:00"} for ticket in (kept, retired)]
        card = _pending_owner_card("held-review:set:abc", private_context={"held_tickets": holds})
        retired.ignore()
        retired.save()

        live_owner_questions()
        card.refresh_from_db()
        assert card.dismissed_at is None

        kept.ignore()
        kept.save()
        live_owner_questions()
        card.refresh_from_db()
        assert card.status == DeferredQuestion.STATUS_DISMISSED
        assert finished_subject_reason(card) == "none of the tickets it names is still held"

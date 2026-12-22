"""An escalation is one internal request row; its deadline raises an owner card or fails the asker."""

import os
from datetime import timedelta

import pytest
from django.test import TestCase
from django.utils import timezone

from teatree.core.answering.escalation import (
    _KIND_SUBJECT,
    ESCALATION_DEADLINE,
    KINDS,
    MARKER_PREFIX,
    UNSERVED_PREFIX,
    EscalationRefusedError,
    answerable_request,
    close_answered_request,
    open_request,
    record_request,
    resume_coordinator,
    settle_expired_escalations,
    settle_request,
)
from teatree.core.modelkit.escalation_kinds import INTERNAL_KIND
from teatree.core.modelkit.owner_decision import ADMIN_RAISABLE_DECISIONS, AdminDecision
from teatree.core.modelkit.question_card import QuestionCard
from teatree.core.models import Task, Ticket
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.loop.question_drain import drain_pending_questions
from tests.factories import SessionFactory, TaskFactory, TicketFactory

_MESSAGE = "Which of the two migration orders should I follow"
_OWNER_RAISABLE = frozenset(
    {"credentials", "money_or_plan", "public_post", "irreversible", "architecture", "product_scope"}
)


def _asker(**task: object) -> Task:
    ticket = TicketFactory.create(state=Ticket.State.WORK_STARTED, short_description="The widget rollout")
    session = SessionFactory.create(ticket=ticket, agent_id="planning")
    return TaskFactory.create(ticket=ticket, session=session, phase="planning", status=Task.Status.CLAIMED, **task)


def _age(row: DeferredQuestion, by: timedelta) -> None:
    DeferredQuestion.objects.filter(pk=row.pk).update(created_at=timezone.now() - by)


class TestTheRequestRow(TestCase):
    def test_a_call_writes_one_internal_row_parked_on_the_asking_task(self) -> None:
        asker = _asker()

        row = record_request(asker, kind=INTERNAL_KIND, message=_MESSAGE)

        assert DeferredQuestion.objects.count() == 1
        assert row.audience == DeferredQuestion.Audience.INTERNAL
        assert row.parked_task_id == asker.pk
        assert row.task_session_id == asker.session_id
        assert row.question == _MESSAGE
        assert row.dedupe_marker.startswith(MARKER_PREFIX)
        assert row.evidence == {"escalation": {"kind": INTERNAL_KIND, "task": asker.pk}}
        assert row.is_pending

    def test_the_same_call_again_returns_the_same_row(self) -> None:
        asker = _asker()

        first = record_request(asker, kind=INTERNAL_KIND, message=_MESSAGE)
        again = record_request(asker, kind=INTERNAL_KIND, message=_MESSAGE)

        assert again.pk == first.pk
        assert DeferredQuestion.objects.count() == 1

    def test_another_message_or_another_task_is_another_request(self) -> None:
        asker = _asker()
        other = _asker()

        rows = {
            record_request(asker, kind=INTERNAL_KIND, message=_MESSAGE).pk,
            record_request(asker, kind=INTERNAL_KIND, message=f"{_MESSAGE} first").pk,
            record_request(other, kind=INTERNAL_KIND, message=_MESSAGE).pk,
            record_request(asker, kind=AdminDecision.ARCHITECTURE, message=_MESSAGE).pk,
        }

        assert len(rows) == 4

    def test_an_unknown_kind_is_refused_naming_the_valid_ones_and_writes_nothing(self) -> None:
        with pytest.raises(EscalationRefusedError) as raised:
            record_request(_asker(), kind="spend_money", message=_MESSAGE)

        assert all(kind in str(raised.value) for kind in (INTERNAL_KIND, *AdminDecision))
        assert not DeferredQuestion.objects.exists()

    def test_a_blank_message_is_refused(self) -> None:
        with pytest.raises(EscalationRefusedError):
            record_request(_asker(), kind=INTERNAL_KIND, message="   ")


class TestTheDeadlineIsTenMinutes(TestCase):
    def test_a_request_unanswered_for_eleven_minutes_is_settled(self) -> None:
        asker = _asker()
        _age(record_request(asker, kind=INTERNAL_KIND, message=_MESSAGE), timedelta(minutes=11))

        assert settle_expired_escalations() == 1

    def test_a_request_of_nine_minutes_is_still_open(self) -> None:
        asker = _asker()
        row = record_request(asker, kind=INTERNAL_KIND, message=_MESSAGE)
        _age(row, timedelta(minutes=9))

        assert open_request(asker.ticket_id) == row
        assert settle_expired_escalations() == 0


class TestOpenRequests(TestCase):
    def test_a_pending_request_is_open_for_its_tickets_thread_only(self) -> None:
        asker = _asker()
        row = record_request(asker, kind=INTERNAL_KIND, message=_MESSAGE)

        assert open_request(asker.ticket_id) == row
        assert open_request(_asker().ticket_id) is None

    def test_an_answered_or_dismissed_request_is_no_longer_open(self) -> None:
        for resolve in (
            lambda row: row.apply_answer("go with the first", resolved_via="agent"),
            lambda row: row.mark_stale("asker moved on"),
        ):
            asker = _asker()
            row = record_request(asker, kind=INTERNAL_KIND, message=_MESSAGE)
            resolve(row)

            assert open_request(asker.ticket_id) is None

    def test_a_request_past_its_deadline_is_no_longer_open(self) -> None:
        asker = _asker()
        row = record_request(asker, kind=INTERNAL_KIND, message=_MESSAGE)

        _age(row, ESCALATION_DEADLINE + timedelta(seconds=1))

        assert open_request(asker.ticket_id) is None

    def test_the_newest_open_request_of_a_ticket_is_the_one_returned(self) -> None:
        asker = _asker()
        record_request(asker, kind=INTERNAL_KIND, message=_MESSAGE)
        newest = record_request(asker, kind=INTERNAL_KIND, message=f"{_MESSAGE} again")

        assert open_request(asker.ticket_id) == newest

    def test_an_owner_audience_row_is_never_a_request_whatever_its_marker(self) -> None:
        asker = _asker()
        DeferredQuestion.objects.create(
            question="Is this fine?",
            audience=DeferredQuestion.Audience.ADMIN_QUESTION,
            dedupe_marker=f"{MARKER_PREFIX}forged",
            parked_task=asker,
        )

        assert open_request(asker.ticket_id) is None

    def test_an_owner_card_on_the_same_ticket_is_not_a_request(self) -> None:
        asker = _asker()
        DeferredQuestion.record("Is this fine?", parked_task=asker, dedupe_marker="needs-input:1:abc")

        assert open_request(asker.ticket_id) is None


class TestAnAnswerableRequest(TestCase):
    def _worker(self, asker: Task, phase: str, status: str = Task.Status.CLAIMED) -> Task:
        session = SessionFactory.create(ticket=asker.ticket, agent_id=phase)
        return TaskFactory.create(ticket=asker.ticket, session=session, phase=phase, status=status)

    def test_an_open_request_whose_asker_is_the_only_running_task_is_answerable(self) -> None:
        asker = _asker()
        row = record_request(asker, kind=INTERNAL_KIND, message=_MESSAGE)

        assert answerable_request(asker.ticket_id) == row

    def test_the_answering_task_that_reads_it_is_not_a_second_asker(self) -> None:
        asker = _asker()
        row = record_request(asker, kind=INTERNAL_KIND, message=_MESSAGE)
        self._worker(asker, "answering")

        assert answerable_request(asker.ticket_id) == row

    def test_tasks_of_the_ticket_that_already_finished_do_not_count(self) -> None:
        asker = _asker()
        row = record_request(asker, kind=INTERNAL_KIND, message=_MESSAGE)
        self._worker(asker, "coding", Task.Status.COMPLETED)

        assert answerable_request(asker.ticket_id) == row

    def test_another_running_task_of_the_ticket_leaves_nobody_to_name_as_the_asker(self) -> None:
        asker = _asker()
        record_request(asker, kind=INTERNAL_KIND, message=_MESSAGE)
        self._worker(asker, "coding")

        assert answerable_request(asker.ticket_id) is None

    def test_an_asker_that_stopped_running_leaves_the_request_unanswerable(self) -> None:
        asker = _asker()
        record_request(asker, kind=INTERNAL_KIND, message=_MESSAGE)
        self._worker(asker, "coding")
        Task.objects.filter(pk=asker.pk).update(status=Task.Status.COMPLETED)

        assert answerable_request(asker.ticket_id) is None

    def test_a_request_whose_asking_task_is_gone_is_unanswerable(self) -> None:
        asker = _asker()
        row = record_request(asker, kind=INTERNAL_KIND, message=_MESSAGE)
        DeferredQuestion.objects.filter(pk=row.pk).update(parked_task=None)

        assert answerable_request(asker.ticket_id) is None

    def test_a_ticket_with_no_open_request_has_nothing_to_answer(self) -> None:
        assert answerable_request(_asker().ticket_id) is None

    def test_a_request_past_its_deadline_is_unanswerable(self) -> None:
        asker = _asker()
        _age(record_request(asker, kind=INTERNAL_KIND, message=_MESSAGE), ESCALATION_DEADLINE + timedelta(seconds=1))

        assert answerable_request(asker.ticket_id) is None


class TestAnsweringARequestClosesIt(TestCase):
    def test_the_deadline_then_raises_no_card_and_fails_no_task(self) -> None:
        for kind in (INTERNAL_KIND, AdminDecision.ARCHITECTURE.value):
            asker = _asker()
            row = record_request(asker, kind=kind, message=_MESSAGE)

            close_answered_request(row)
            _age(row, ESCALATION_DEADLINE + timedelta(minutes=1))

            assert settle_expired_escalations() == 0
            asker.refresh_from_db()
            assert asker.status == Task.Status.CLAIMED
            assert not DeferredQuestion.owner_pending().exists()

    def test_the_request_is_closed_by_the_coordinator_and_no_longer_open(self) -> None:
        asker = _asker()
        row = record_request(asker, kind=INTERNAL_KIND, message=_MESSAGE)

        close_answered_request(row)

        row.refresh_from_db()
        assert not row.is_pending
        assert row.resolved_via == DeferredQuestion.ResolvedVia.STALE
        assert row.dismissed_reason == "answered by the coordinator"
        assert [audit.resolver_id for audit in row.audits.all()] == ["coordinator_reply"]
        assert open_request(asker.ticket_id) is None

    def test_a_request_the_deadline_already_settled_is_left_as_it_was(self) -> None:
        asker = _asker()
        row = record_request(asker, kind=AdminDecision.ARCHITECTURE, message=_MESSAGE)
        _age(row, ESCALATION_DEADLINE + timedelta(minutes=1))
        settle_expired_escalations()
        row.refresh_from_db()
        settled_reason = row.dismissed_reason

        close_answered_request(row)

        row.refresh_from_db()
        assert row.dismissed_reason == settled_reason


class TestTheThreadsCoordinatorTask(TestCase):
    def test_another_tickets_answering_task_is_never_the_coordinator(self) -> None:
        other = TicketFactory.create(state=Ticket.State.WORK_STARTED)
        TaskFactory.create(
            ticket=other,
            session=SessionFactory.create(ticket=other, agent_id="answering"),
            phase="answering",
            status=Task.Status.COMPLETED,
        )

        assert resume_coordinator(_asker().ticket_id, event_id="escalation:7", message="x") is None

    def test_a_later_request_resumes_the_continuation_that_already_ran(self) -> None:
        asker = _asker()
        TaskFactory.create(
            ticket=asker.ticket,
            session=SessionFactory.create(ticket=asker.ticket, agent_id="answering"),
            phase="answering",
            status=Task.Status.COMPLETED,
        )
        first = resume_coordinator(asker.ticket_id, event_id="escalation:7", message="first request")
        assert first is not None
        Task.objects.filter(pk=first.pk).update(status=Task.Status.COMPLETED)

        second = resume_coordinator(asker.ticket_id, event_id="escalation:8", message="second request")

        assert second is not None
        assert second.parent_task_id == first.pk

    def test_resuming_it_queues_one_child_carrying_the_request(self) -> None:
        asker = _asker()
        parent = TaskFactory.create(
            ticket=asker.ticket,
            session=SessionFactory.create(ticket=asker.ticket, agent_id="answering"),
            phase="answering",
            status=Task.Status.COMPLETED,
        )

        child = resume_coordinator(asker.ticket_id, event_id="escalation:7", message="the fenced request")
        again = resume_coordinator(asker.ticket_id, event_id="escalation:7", message="the fenced request")

        assert child is not None
        assert again == child
        assert child.parent_task_id == parent.pk
        assert child.phase == "answering"
        assert "the fenced request" in child.execution_reason

    def test_a_second_request_joins_the_continuation_still_queued(self) -> None:
        asker = _asker()
        TaskFactory.create(
            ticket=asker.ticket,
            session=SessionFactory.create(ticket=asker.ticket, agent_id="answering"),
            phase="answering",
            status=Task.Status.COMPLETED,
        )

        first = resume_coordinator(asker.ticket_id, event_id="escalation:7", message="first request")
        second = resume_coordinator(asker.ticket_id, event_id="owner-reply:9", message="owner reply")

        assert first is not None
        assert second == first
        assert "first request" in second.execution_reason
        assert "owner reply" in second.execution_reason
        assert Task.objects.filter(phase="answering").count() == 2

    def test_a_repeat_after_the_continuation_ran_queues_nothing_new(self) -> None:
        asker = _asker()
        TaskFactory.create(
            ticket=asker.ticket,
            session=SessionFactory.create(ticket=asker.ticket, agent_id="answering"),
            phase="answering",
            status=Task.Status.COMPLETED,
        )
        child = resume_coordinator(asker.ticket_id, event_id="escalation:7", message="the request")
        assert child is not None
        Task.objects.filter(pk=child.pk).update(status=Task.Status.COMPLETED)

        assert resume_coordinator(asker.ticket_id, event_id="escalation:7", message="the request") == child
        assert Task.objects.filter(phase="answering").count() == 2

    def test_nothing_is_resumed_when_the_ticket_has_no_answering_task(self) -> None:
        asker = _asker()

        assert resume_coordinator(asker.ticket_id, event_id="escalation:7", message="x") is None
        assert Task.objects.filter(parent_task__isnull=False).count() == 0


class TestTheDeadline(TestCase):
    def _expired(self, kind: str, asker: Task | None = None) -> tuple[Task, DeferredQuestion]:
        asker = asker or _asker()
        row = record_request(asker, kind=kind, message=_MESSAGE)
        _age(row, ESCALATION_DEADLINE + timedelta(minutes=1))
        row.refresh_from_db()
        return asker, row

    def test_an_owner_raisable_kind_raises_exactly_one_owner_card_and_closes_the_request(self) -> None:
        asker, row = self._expired(AdminDecision.ARCHITECTURE)

        assert settle_expired_escalations() == 1
        assert settle_expired_escalations() == 0

        cards = DeferredQuestion.owner_pending()
        assert cards.count() == 1
        card = cards.get()
        assert card.parked_task_id == asker.pk
        assert card.evidence["decision"] == "architecture"
        assert _MESSAGE in card.evidence["quoted"]
        row.refresh_from_db()
        assert not row.is_pending
        assert "owner" in row.dismissed_reason
        asker.refresh_from_db()
        assert asker.status == Task.Status.CLAIMED

    def test_the_cards_subjects_are_exactly_the_kinds_the_owner_may_be_asked_about(self) -> None:
        assert set(_KIND_SUBJECT) == set(ADMIN_RAISABLE_DECISIONS)
        assert {kind.value for kind in _KIND_SUBJECT} == _OWNER_RAISABLE

    def test_each_owner_raisable_kind_raises_one_card_of_that_kind_that_names_its_subject(self) -> None:
        raisable = [kind for kind in KINDS if kind in _OWNER_RAISABLE]
        assert set(raisable) == _OWNER_RAISABLE
        for kind in raisable:
            with self.subTest(kind=kind):
                DeferredQuestion.objects.all().delete()
                asker, _row = self._expired(kind)

                assert settle_expired_escalations() == 1

                card = DeferredQuestion.owner_pending().get()
                assert QuestionCard.from_row(card.evidence, card.options_json).decision == AdminDecision(kind)
                assert _KIND_SUBJECT[AdminDecision(kind)] in card.question
                assert card.parked_task_id == asker.pk

    def test_a_kind_that_is_not_owner_raisable_fails_the_asker_with_a_typed_reason_and_no_card(self) -> None:
        unraisable = [kind for kind in KINDS if kind not in _OWNER_RAISABLE]
        assert set(unraisable) == {INTERNAL_KIND}
        for kind in unraisable:
            asker, row = self._expired(kind)

            assert settle_expired_escalations() == 1

            asker.refresh_from_db()
            assert asker.status == Task.Status.FAILED
            assert asker.failure_reason.startswith(UNSERVED_PREFIX)
            row.refresh_from_db()
            assert not row.is_pending
        assert not DeferredQuestion.owner_pending().exists()

    def test_a_request_from_a_colleagues_merge_request_review_fails_the_asker_and_raises_no_card(self) -> None:
        reviewer = TicketFactory.create(issue_url="https://github.com/acme/widgets/pull/75", role=Ticket.Role.REVIEWER)
        session = SessionFactory.create(ticket=reviewer, agent_id="reviewing")
        reviewing = TaskFactory.create(ticket=reviewer, session=session, phase="reviewing", status=Task.Status.CLAIMED)
        asker, _row = self._expired(AdminDecision.ARCHITECTURE, reviewing)

        assert settle_expired_escalations() == 1
        assert settle_expired_escalations() == 0

        asker.refresh_from_db()
        assert asker.status == Task.Status.FAILED
        assert asker.failure_reason.startswith(UNSERVED_PREFIX)
        assert not DeferredQuestion.owner_pending().exists()

    def test_the_raised_card_is_keyed_by_its_request(self) -> None:
        _asker_task, row = self._expired(AdminDecision.ARCHITECTURE)

        settle_expired_escalations()

        assert DeferredQuestion.owner_pending().get().dedupe_marker == f"esc-owner:{row.pk}"

    def test_failing_the_asker_leaves_a_live_holders_claim_for_its_own_unwind(self) -> None:
        asker = _asker(claimed_by="worker-1", owner_pid=os.getpid())
        _asker_task, _row = self._expired(INTERNAL_KIND, asker)

        settle_expired_escalations()

        asker.refresh_from_db()
        assert asker.status == Task.Status.FAILED
        assert asker.claimed_by == "worker-1"

    def test_a_request_whose_asking_task_is_gone_is_closed_without_a_card(self) -> None:
        asker, row = self._expired(AdminDecision.ARCHITECTURE)
        DeferredQuestion.objects.filter(pk=row.pk).update(parked_task=None)

        assert settle_expired_escalations() == 1

        assert not DeferredQuestion.objects.get(pk=row.pk).is_pending
        assert not DeferredQuestion.owner_pending().exists()
        asker.refresh_from_db()
        assert asker.status == Task.Status.CLAIMED

    def test_a_request_deleted_before_it_was_settled_is_not_settled(self) -> None:
        _asker_task, row = self._expired(AdminDecision.ARCHITECTURE)
        DeferredQuestion.objects.filter(pk=row.pk).delete()

        assert settle_request(row) is False
        assert not DeferredQuestion.owner_pending().exists()

    def test_a_request_that_stopped_pending_before_it_was_settled_is_not_settled_again(self) -> None:
        _asker_task, row = self._expired(AdminDecision.ARCHITECTURE)
        row.apply_answer("go with the first", resolved_via="agent")

        assert settle_request(row) is False
        assert not DeferredQuestion.owner_pending().exists()

    def test_a_request_inside_its_deadline_is_left_alone(self) -> None:
        asker = _asker()
        record_request(asker, kind=AdminDecision.ARCHITECTURE, message=_MESSAGE)

        assert settle_expired_escalations() == 0
        assert not DeferredQuestion.owner_pending().exists()
        asker.refresh_from_db()
        assert asker.status == Task.Status.CLAIMED

    def test_a_request_whose_asker_already_finished_is_closed_without_a_card_or_a_failure(self) -> None:
        asker, row = self._expired(AdminDecision.ARCHITECTURE)
        Task.objects.filter(pk=asker.pk).update(status=Task.Status.COMPLETED)

        assert settle_expired_escalations() == 1

        row.refresh_from_db()
        assert not row.is_pending
        assert not DeferredQuestion.owner_pending().exists()
        asker.refresh_from_db()
        assert asker.status == Task.Status.COMPLETED

    def test_an_answered_request_is_never_settled(self) -> None:
        _asker_task, row = self._expired(AdminDecision.ARCHITECTURE)
        row.apply_answer("go with the first", resolved_via="agent")

        assert settle_expired_escalations() == 0
        assert not DeferredQuestion.owner_pending().exists()


class TestTheTickDrainLeavesAnOpenRequestAlone(TestCase):
    def test_a_request_inside_its_deadline_survives_the_drain(self) -> None:
        asker = _asker()
        row = record_request(asker, kind=INTERNAL_KIND, message=_MESSAGE)

        drain_pending_questions()

        row.refresh_from_db()
        assert row.is_pending
        assert open_request(asker.ticket_id) == row

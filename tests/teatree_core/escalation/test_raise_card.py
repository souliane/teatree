"""Tests for teatree.core.escalation.raise_card — dedup / self-resolve / compose-and-record."""

import datetime as dt
from dataclasses import replace

import pytest
from django.test import TestCase
from django.utils import timezone

from teatree.core.answering.escalation import ESCALATION_DEADLINE, close_answered_request, settle_expired_escalations
from teatree.core.escalation.raise_card import (
    SELF_RESOLVERS,
    Dispatched,
    EscalationFacts,
    Held,
    SelfResolved,
    SituationKind,
    held_markers,
    hold_task_card,
    raise_card,
)
from teatree.core.modelkit.owner_decision import ADMIN_KEPT_DECISIONS, AdminDecision
from teatree.core.modelkit.question_card import CardOption, QuestionCard
from teatree.core.models import DeferredQuestion, EscalationRequest, Task
from teatree.core.models.pending_pull_request import FAILED_TASK_ERROR, MAX_ESCALATION_ATTEMPTS
from teatree.utils.standing_conversation import standing_conversation_anchor
from tests.factories import SessionFactory, TaskFactory, TicketFactory


def _facts(ticket, *, marker: str = "pending-pr-stuck:999") -> EscalationFacts:
    return EscalationFacts(
        situation_kind=SituationKind.PENDING_PR_STUCK,
        dedupe_marker=marker,
        checked=("The pull request is still owed.",),
        blocker="Only you can stop reminders while a pull request is still owed.",
        subject="pending-pr:999",
        ticket=ticket,
    )


class SelfResolvesWithoutRecordingAnything(TestCase):
    """(b): a self-resolver hit records nothing and returns the typed outcome."""

    def test_self_resolved_records_zero_deferred_questions(self) -> None:
        ticket = TicketFactory()
        with pytest.MonkeyPatch().context() as patch:
            patch.setitem(SELF_RESOLVERS, SituationKind.PENDING_PR_STUCK, lambda _f, _c: "resolved because X")
            outcome = raise_card(_facts(ticket), decision=AdminDecision.IRREVERSIBLE)

        assert outcome == SelfResolved(reason="resolved because X")
        assert DeferredQuestion.objects.count() == 0
        assert EscalationRequest.objects.count() == 0
        assert Task.objects.filter(phase="escalation_composing").count() == 0

    def test_a_resolver_miss_falls_through_to_dispatch(self) -> None:
        """Paired positive: with NO self-resolver hit, the same call dispatches instead."""
        ticket = TicketFactory()

        outcome = raise_card(_facts(ticket), decision=AdminDecision.IRREVERSIBLE)

        assert isinstance(outcome, Dispatched)
        assert EscalationRequest.objects.count() == 1


class SecondCallMakesNoFurtherDispatch(TestCase):
    """(c): identical facts dispatch exactly once; a repeat call while in flight is a no-op."""

    def test_second_call_with_identical_facts_is_held(self) -> None:
        ticket = TicketFactory()
        facts = _facts(ticket)

        first = raise_card(facts, decision=AdminDecision.IRREVERSIBLE)
        assert isinstance(first, Dispatched)
        assert Task.objects.filter(phase="escalation_composing").count() == 1

        second = raise_card(facts, decision=AdminDecision.IRREVERSIBLE)

        assert second == Held()
        assert Task.objects.filter(phase="escalation_composing").count() == 1

    def test_an_existing_deferred_question_for_the_marker_is_held_with_no_request(self) -> None:
        ticket = TicketFactory()
        facts = _facts(ticket, marker="pending-pr-stuck:other")
        DeferredQuestion.objects.create(question="Already asked?", dedupe_marker=facts.dedupe_marker)

        outcome = raise_card(facts, decision=AdminDecision.IRREVERSIBLE)

        assert outcome == Held()
        assert EscalationRequest.objects.count() == 0


def _end_task(request: EscalationRequest, status: str) -> None:
    task = request.task
    assert task is not None
    task.status = status
    task.save(update_fields=["status"])


def _age_last_attempt(request: EscalationRequest, *, hours: int = 2) -> None:
    EscalationRequest.objects.filter(pk=request.pk).update(last_attempt_at=timezone.now() - dt.timedelta(hours=hours))


class AFailingComposerIsRetriedHourlyAndNeverHeldForEver(TestCase):
    """A failing composer costs one Task an hour, turns the doctor red after three, and is never dropped."""

    def test_a_failed_task_counts_as_an_attempt_once_and_is_not_redispatched_within_the_hour(self) -> None:
        facts = _facts(TicketFactory())
        raise_card(facts, decision=AdminDecision.IRREVERSIBLE)
        request = EscalationRequest.objects.get()
        _end_task(request, Task.Status.FAILED)

        outcomes = [raise_card(facts, decision=AdminDecision.IRREVERSIBLE) for _ in range(3)]

        assert outcomes == [Held(), Held(), Held()]
        request.refresh_from_db()
        assert request.attempts == 1
        assert request.last_error.startswith(FAILED_TASK_ERROR)
        assert request.task is None
        assert Task.objects.filter(phase="escalation_composing").count() == 1

    def test_it_is_redispatched_once_the_hour_has_passed(self) -> None:
        facts = _facts(TicketFactory())
        raise_card(facts, decision=AdminDecision.IRREVERSIBLE)
        request = EscalationRequest.objects.get()
        _end_task(request, Task.Status.FAILED)
        raise_card(facts, decision=AdminDecision.IRREVERSIBLE)
        _age_last_attempt(request)

        outcome = raise_card(facts, decision=AdminDecision.IRREVERSIBLE)

        assert isinstance(outcome, Dispatched)
        assert Task.objects.filter(phase="escalation_composing").count() == 2
        request.refresh_from_db()
        assert request.task == outcome.task

    def test_three_failures_turn_the_request_overdue_and_the_retries_go_on(self) -> None:
        facts = _facts(TicketFactory())
        raise_card(facts, decision=AdminDecision.IRREVERSIBLE)
        request = EscalationRequest.objects.get()
        for _ in range(MAX_ESCALATION_ATTEMPTS):
            _end_task(request, Task.Status.FAILED)
            raise_card(facts, decision=AdminDecision.IRREVERSIBLE)
            _age_last_attempt(request)
            assert isinstance(raise_card(facts, decision=AdminDecision.IRREVERSIBLE), Dispatched)
            request.refresh_from_db()

        assert request.attempts == MAX_ESCALATION_ATTEMPTS
        assert list(EscalationRequest.objects.overdue()) == [request]
        assert Task.objects.filter(phase="escalation_composing").count() == MAX_ESCALATION_ATTEMPTS + 1

    def test_three_rejected_compositions_hold_the_request_for_an_hour_not_for_ever(self) -> None:
        facts = _facts(TicketFactory())
        raise_card(facts, decision=AdminDecision.IRREVERSIBLE)
        request = EscalationRequest.objects.get()
        _end_task(request, Task.Status.COMPLETED)
        for _ in range(MAX_ESCALATION_ATTEMPTS):
            request.record_rejected_composition(error="rejected")

        within_the_hour = raise_card(facts, decision=AdminDecision.IRREVERSIBLE)
        _age_last_attempt(request)
        after_the_hour = raise_card(facts, decision=AdminDecision.IRREVERSIBLE)

        assert within_the_hour == Held()
        assert isinstance(after_the_hour, Dispatched)
        assert Task.objects.filter(phase="escalation_composing").count() == 2


class TwoMarkersOnOneTicketShareTheOneComposingTask(TestCase):
    """A second situation on the same ticket never mints a parallel composing Task."""

    def test_a_second_marker_on_the_same_ticket_is_held_while_the_first_composes(self) -> None:
        ticket = TicketFactory()
        first = raise_card(_facts(ticket, marker="pending-pr-stuck:1"), decision=AdminDecision.IRREVERSIBLE)
        assert isinstance(first, Dispatched)

        second = raise_card(_facts(ticket, marker="pending-pr-stuck:2"), decision=AdminDecision.IRREVERSIBLE)

        assert second == Held()
        assert Task.objects.filter(phase="escalation_composing").count() == 1
        assert EscalationRequest.objects.count() == 1


class ARetryDueWhileASiblingComposesIsHeld(TestCase):
    """A request whose retry is due never binds to the Task a sibling request on its ticket is composing."""

    def _failed_request_and_composing_sibling(self) -> tuple[EscalationFacts, EscalationRequest, Task]:
        ticket = TicketFactory()
        facts = _facts(ticket, marker="pending-pr-stuck:1")
        raise_card(facts, decision=AdminDecision.IRREVERSIBLE)
        request = EscalationRequest.objects.get(dedupe_marker=facts.dedupe_marker)
        _end_task(request, Task.Status.FAILED)
        raise_card(facts, decision=AdminDecision.IRREVERSIBLE)
        _age_last_attempt(request)
        sibling = raise_card(_facts(ticket, marker="pending-pr-stuck:2"), decision=AdminDecision.IRREVERSIBLE)
        assert isinstance(sibling, Dispatched)
        return facts, request, sibling.task

    def test_it_is_held_and_stays_unbound_from_the_siblings_task(self) -> None:
        facts, request, sibling_task = self._failed_request_and_composing_sibling()

        outcome = raise_card(facts, decision=AdminDecision.IRREVERSIBLE)

        assert outcome == Held()
        request.refresh_from_db()
        assert request.task != sibling_task
        assert Task.objects.filter(phase="escalation_composing").count() == 2

    def test_it_is_redispatched_once_the_sibling_has_ended(self) -> None:
        facts, request, sibling_task = self._failed_request_and_composing_sibling()
        raise_card(facts, decision=AdminDecision.IRREVERSIBLE)
        Task.objects.filter(pk=sibling_task.pk).update(status=Task.Status.COMPLETED)

        outcome = raise_card(facts, decision=AdminDecision.IRREVERSIBLE)

        assert isinstance(outcome, Dispatched)
        request.refresh_from_db()
        assert request.task == outcome.task


class HeldMarkersBatchesTheInFlightCheck(TestCase):
    """held_markers answers raise_card's own in-flight Held condition without a per-row query."""

    def test_an_in_flight_marker_is_reported_held(self) -> None:
        ticket = TicketFactory()
        facts = _facts(ticket)
        raise_card(facts, decision=AdminDecision.IRREVERSIBLE)

        assert held_markers([facts.dedupe_marker, "pending-pr-stuck:never-raised"]) == {facts.dedupe_marker}

    def test_a_request_whose_task_already_completed_under_the_ceiling_is_not_held(self) -> None:
        ticket = TicketFactory()
        facts = _facts(ticket)
        raise_card(facts, decision=AdminDecision.IRREVERSIBLE)
        request = EscalationRequest.objects.get()
        composing_task = request.task
        assert composing_task is not None
        composing_task.status = Task.Status.COMPLETED
        composing_task.save(update_fields=["status"])

        assert held_markers([facts.dedupe_marker]) == set()

    def test_a_failed_task_is_not_held_until_it_has_been_counted_then_it_is_held_for_the_hour(self) -> None:
        ticket = TicketFactory()
        facts = _facts(ticket)
        raise_card(facts, decision=AdminDecision.IRREVERSIBLE)
        request = EscalationRequest.objects.get()
        _end_task(request, Task.Status.FAILED)

        assert held_markers([facts.dedupe_marker]) == set()
        raise_card(facts, decision=AdminDecision.IRREVERSIBLE)
        assert held_markers([facts.dedupe_marker]) == {facts.dedupe_marker}


def _running_task(ticket) -> Task:
    session = SessionFactory.create(ticket=ticket, agent_id="planning")
    return TaskFactory.create(ticket=ticket, session=session, phase="planning", status=Task.Status.CLAIMED)


def _task_facts(task: Task, *, marker: str = "task-need:1") -> EscalationFacts:
    return replace(_facts(task.ticket, marker=marker), task=task)


def _standing_coordinator(*, running: bool = False) -> Task:
    ticket = TicketFactory.create(
        issue_url=standing_conversation_anchor(overlay="t3-teatree", phase="coordinating", requester="U-OWNER")
    )
    session = SessionFactory.create(ticket=ticket, agent_id="coordinating")
    if running:
        TaskFactory.create(
            ticket=ticket,
            session=session,
            phase="coordinating",
            status=Task.Status.CLAIMED,
            lease_expires_at=timezone.now() + dt.timedelta(minutes=5),
        )
    return TaskFactory.create(ticket=ticket, session=session, phase="coordinating", status=Task.Status.COMPLETED)


def _requests() -> list[DeferredQuestion]:
    return list(DeferredQuestion.internal_pending().filter(dedupe_marker__startswith="esc:"))


def _age(row: DeferredQuestion, minutes: int) -> None:
    DeferredQuestion.objects.filter(pk=row.pk).update(created_at=timezone.now() - dt.timedelta(minutes=minutes))


class ACardForARunningTaskWaitsForTheCoordinator(TestCase):
    """A running task's card becomes a coordinator request and is Held; nothing reaches the owner yet."""

    def setUp(self) -> None:
        self.task = _running_task(TicketFactory())
        self.coordinator = _standing_coordinator()

    def test_the_card_becomes_a_request_to_the_coordinator_and_is_held(self) -> None:
        outcome = raise_card(_task_facts(self.task), decision=AdminDecision.ARCHITECTURE)

        (request,) = _requests()
        assert outcome == Held()
        assert request.parked_task_id == self.task.pk
        assert request.evidence["escalation"]["fenced_card"]["dedupe_marker"] == "task-need:1"
        assert "pending-pr:999" in request.question
        assert (EscalationRequest.objects.count(), DeferredQuestion.owner_pending().count()) == (0, 0)
        assert Task.objects.filter(phase="escalation_composing").count() == 0

    def test_the_standing_coordinator_is_asked_with_the_request(self) -> None:
        raise_card(_task_facts(self.task), decision=AdminDecision.ARCHITECTURE)

        (request,) = _requests()
        child = Task.objects.get(parent_task=self.coordinator)
        assert f"escalation:{request.pk}" in child.execution_reason
        assert "pending-pr:999" in child.execution_reason

    def test_a_repeat_while_it_waits_is_held_and_asks_once(self) -> None:
        facts = _task_facts(self.task)

        outcomes = [raise_card(facts, decision=AdminDecision.ARCHITECTURE) for _ in range(3)]

        assert outcomes == [Held(), Held(), Held()]
        assert len(_requests()) == 1
        assert Task.objects.filter(parent_task=self.coordinator).count() == 1

    def test_only_the_kinds_the_owner_does_not_keep_wait(self) -> None:
        assert set(AdminDecision) - ADMIN_KEPT_DECISIONS == {AdminDecision.ARCHITECTURE, AdminDecision.PRODUCT_SCOPE}
        for number, decision in enumerate(AdminDecision):
            with self.subTest(decision=decision):
                task = _running_task(TicketFactory())
                outcome = raise_card(_task_facts(task, marker=f"task-need:{number}"), decision=decision)

                assert (outcome == Held()) is (decision not in ADMIN_KEPT_DECISIONS)

    def test_an_owner_kept_kind_is_carded_at_once_and_never_becomes_a_coordinator_request(self) -> None:
        for number, decision in enumerate(sorted(ADMIN_KEPT_DECISIONS)):
            with self.subTest(decision=decision):
                task = _running_task(TicketFactory())
                outcome = raise_card(_task_facts(task, marker=f"kept:{number}"), decision=decision)

                assert isinstance(outcome, Dispatched)
        assert _requests() == []

    def test_a_task_that_is_not_running_is_not_fenced(self) -> None:
        Task.objects.filter(pk=self.task.pk).update(status=Task.Status.COMPLETED)
        self.task.refresh_from_db()

        assert isinstance(raise_card(_task_facts(self.task), decision=AdminDecision.ARCHITECTURE), Dispatched)
        assert _requests() == []

    def test_a_card_with_no_task_is_not_fenced(self) -> None:
        assert isinstance(raise_card(_facts(TicketFactory()), decision=AdminDecision.ARCHITECTURE), Dispatched)


class ACoordinatorThatDoesNotAnswerLeavesTheOriginalCard(TestCase):
    """The held card is raised once the request settles unanswered, and the task never waits for ever."""

    def setUp(self) -> None:
        self.task = _running_task(TicketFactory())
        self.facts = _task_facts(self.task)
        _standing_coordinator(running=True)
        raise_card(self.facts, decision=AdminDecision.ARCHITECTURE)
        (self.request,) = _requests()

    def test_before_the_deadline_nothing_is_raised(self) -> None:
        _age(self.request, int(ESCALATION_DEADLINE.total_seconds() // 60) - 1)

        assert settle_expired_escalations() == 0
        assert EscalationRequest.objects.count() == 0

    def test_after_the_deadline_the_original_card_is_raised_and_says_the_coordinator_did_not_answer(self) -> None:
        _age(self.request, int(ESCALATION_DEADLINE.total_seconds() // 60) + 1)

        assert settle_expired_escalations() == 1

        raised = EscalationRequest.objects.get()
        assert raised.dedupe_marker == self.facts.dedupe_marker
        assert raised.decision == AdminDecision.ARCHITECTURE.value
        assert raised.ticket_id == self.facts.ticket.pk
        assert raised.facts["subject"] == self.facts.subject
        assert raised.facts["blocker"] == self.facts.blocker
        assert raised.facts["checked"][1:] == list(self.facts.checked)
        assert "coordinator" in raised.facts["checked"][0]
        assert "did not answer" in raised.facts["checked"][0]
        assert Task.objects.filter(phase="escalation_composing").count() == 1
        self.request.refresh_from_db()
        assert not self.request.is_pending

    def test_the_card_is_raised_once_whatever_calls_again(self) -> None:
        _age(self.request, int(ESCALATION_DEADLINE.total_seconds() // 60) + 1)
        settle_expired_escalations()

        assert raise_card(self.facts, decision=AdminDecision.ARCHITECTURE) == Held()
        assert settle_expired_escalations() == 0
        assert EscalationRequest.objects.count() == 1
        assert _requests() == []

    def test_a_card_the_task_raises_again_after_the_deadline_passes_the_fence(self) -> None:
        _age(self.request, int(ESCALATION_DEADLINE.total_seconds() // 60) + 1)
        settle_expired_escalations()
        EscalationRequest.objects.all().delete()
        Task.objects.filter(phase="escalation_composing").delete()

        assert isinstance(raise_card(self.facts, decision=AdminDecision.ARCHITECTURE), Dispatched)

    def test_a_task_that_finished_while_waiting_still_leaves_its_card(self) -> None:
        Task.objects.filter(pk=self.task.pk).update(status=Task.Status.COMPLETED)
        _age(self.request, int(ESCALATION_DEADLINE.total_seconds() // 60) + 1)

        assert settle_expired_escalations() == 1

        assert EscalationRequest.objects.get().dedupe_marker == self.facts.dedupe_marker

    def test_a_request_the_coordinator_answered_raises_no_card(self) -> None:
        close_answered_request(self.request)
        _age(self.request, int(ESCALATION_DEADLINE.total_seconds() // 60) + 1)

        assert settle_expired_escalations() == 0
        assert EscalationRequest.objects.count() == 0


_QUESTION = "Which of the two migration orders should we use?"
_MARKER = "architecture:migration-order"


def _original_card(decision: AdminDecision = AdminDecision.ARCHITECTURE) -> QuestionCard:
    return QuestionCard(
        decision=decision,
        checked=("No recorded answer covers it.",),
        blocker="Only the owner can choose.",
        why="The answer changes what the factory does next.",
        options=(
            CardOption("Backfill first", "I run the backfill before the migration.", recommended=True),
            CardOption("Migrate first", "I migrate before the backfill."),
        ),
    )


def _held(task: Task, *, decision: AdminDecision = AdminDecision.ARCHITECTURE) -> bool:
    return hold_task_card(task, _QUESTION, _original_card(decision), dedupe_marker=_MARKER)


class AHeldTaskCardKeepsItsOriginalQuestion(TestCase):
    """A card a task wrote is held for the coordinator, then raised with its own question and options."""

    def setUp(self) -> None:
        self.task = _running_task(TicketFactory(short_description="Order of the backfill and the migration"))
        _standing_coordinator(running=True)

    def test_a_card_the_owner_does_not_keep_is_held_and_the_request_carries_the_question(self) -> None:
        assert _held(self.task) is True

        (request,) = _requests()
        assert request.question == _QUESTION
        assert request.evidence["escalation"]["fenced_card"]["question"] == _QUESTION
        assert not DeferredQuestion.owner_pending().exists()

    def test_a_repeat_is_held_once(self) -> None:
        assert [_held(self.task), _held(self.task)] == [True, True]
        assert len(_requests()) == 1

    def test_a_card_the_owner_keeps_is_not_held(self) -> None:
        for decision in sorted(ADMIN_KEPT_DECISIONS):
            with self.subTest(decision=decision):
                assert _held(self.task, decision=decision) is False
        assert _requests() == []

    def test_a_task_that_is_not_running_is_not_held(self) -> None:
        Task.objects.filter(pk=self.task.pk).update(status=Task.Status.COMPLETED)
        self.task.refresh_from_db()

        assert _held(self.task) is False

    def test_after_the_deadline_the_original_question_and_options_reach_the_owner_with_the_silence_noted(
        self,
    ) -> None:
        _held(self.task)
        (request,) = _requests()
        _age(request, int(ESCALATION_DEADLINE.total_seconds() // 60) + 1)

        assert settle_expired_escalations() == 1

        row = DeferredQuestion.owner_pending().get()
        card = QuestionCard.from_row(row.evidence, row.options_json)
        original = _original_card()
        assert (row.question, row.dedupe_marker, row.parked_task_id) == (_QUESTION, _MARKER, self.task.pk)
        assert card is not None
        assert card.options == original.options
        assert (card.blocker, card.why, card.decision) == (original.blocker, original.why, original.decision)
        assert card.checked[1:] == original.checked
        assert "did not answer" in card.checked[0]

    def test_a_task_that_finished_while_waiting_still_leaves_its_card(self) -> None:
        _held(self.task)
        (request,) = _requests()
        Task.objects.filter(pk=self.task.pk).update(status=Task.Status.COMPLETED)
        _age(request, int(ESCALATION_DEADLINE.total_seconds() // 60) + 1)

        assert settle_expired_escalations() == 1

        assert DeferredQuestion.owner_pending().get().question == _QUESTION

    def test_asking_again_after_the_deadline_is_not_held_and_adds_no_second_card(self) -> None:
        _held(self.task)
        (request,) = _requests()
        _age(request, int(ESCALATION_DEADLINE.total_seconds() // 60) + 1)
        settle_expired_escalations()

        assert _held(self.task) is False
        assert DeferredQuestion.owner_pending().count() == 1

    def test_a_card_whose_ticket_has_no_title_is_raised_under_the_tickets_fallback_name(self) -> None:
        untitled = _running_task(TicketFactory())
        _held(untitled)
        (request,) = _requests()
        _age(request, int(ESCALATION_DEADLINE.total_seconds() // 60) + 1)

        assert settle_expired_escalations() == 1

        untitled.refresh_from_db()
        assert untitled.status != Task.Status.FAILED
        assert DeferredQuestion.owner_pending().filter(parked_task=untitled).exists()

    def test_a_card_the_coordinator_answered_raises_nothing(self) -> None:
        _held(self.task)
        (request,) = _requests()
        close_answered_request(request)
        _age(request, int(ESCALATION_DEADLINE.total_seconds() // 60) + 1)

        assert settle_expired_escalations() == 0
        assert not DeferredQuestion.owner_pending().exists()

    def test_a_card_that_could_not_be_recorded_later_is_not_held(self) -> None:
        wordy = QuestionCard(
            decision=AdminDecision.ARCHITECTURE,
            checked=tuple(f"fact number {number} that was checked" for number in range(40)),
            blocker="Only the owner can choose.",
            why="The answer changes what the factory does next.",
            options=_original_card().options,
        )

        assert hold_task_card(self.task, _QUESTION, wordy, dedupe_marker=_MARKER) is False
        assert _requests() == []

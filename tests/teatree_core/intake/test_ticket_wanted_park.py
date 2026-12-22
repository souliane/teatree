"""The admin's answer on a "ticket not wanted?" card is applied once: work on it anyway overrules the verdict."""

import pytest
from django.test import TestCase

from teatree.agents.attempt_recorder import record_result_envelope
from teatree.core.answering.appliers import apply_answered
from teatree.core.factory.task_relevance import irrelevance_reason
from teatree.core.intake.ticket_wanted_park import park_if_not_wanted
from teatree.core.modelkit.question_card import URL, internal_shorthand
from teatree.core.models import DeferredQuestion, EscalationRequest, Task, Ticket
from teatree.core.models.ticket_wanted_record import LEAVE_PARKED, WORK_ANYWAY, WantedVerdict
from teatree.types import TICKET_NOT_WANTED_CARD
from tests._card_options import check_offered_choices
from tests._expedite_kit import use_due_label_forge
from tests._issue_forge import record_closing_verdict
from tests.factories import planned_ticket


def _ticket() -> Ticket:
    return planned_ticket(
        overlay="test",
        role=Ticket.Role.AUTHOR,
        state=Ticket.State.WORK_STARTED,
        issue_url="https://gitlab.com/team/repo/-/work_items/40",
    )


def _judged_done(ticket: Ticket) -> Ticket:
    record_closing_verdict(
        ticket, WantedVerdict(verdict="ALREADY_DONE", reason="a merged pull request names the issue")
    )
    return ticket


def _parked_ticket() -> Ticket:
    return _judged_done(_ticket())


def _answer(ticket: Ticket, text: str) -> DeferredQuestion:
    card = DeferredQuestion.record(
        "Close it as done, or work on it?", dedupe_marker=f"{TICKET_NOT_WANTED_CARD}{ticket.pk}"
    )
    card.apply_answer(text, resolved_via=DeferredQuestion.ResolvedVia.SLACK)
    apply_answered()
    card.refresh_from_db()
    return card


class TestTheNotWantedCardAnswer(TestCase):
    def setUp(self) -> None:
        self.forge = use_due_label_forge(self)

    def test_work_on_it_anyway_expedites_the_ticket_and_queues_planning_with_the_admins_words(self) -> None:
        ticket = _parked_ticket()

        card = _answer(ticket, f"{WORK_ANYWAY}\nget rid of vertex")

        ticket.refresh_from_db()
        [planning] = Task.objects.filter(ticket=ticket, status__in=Task.Status.active())
        assert card.applied_at is not None
        assert ticket.due_now
        assert planning.phase == "planning"
        assert "get rid of vertex" in planning.execution_reason

    def test_work_on_it_anyway_keeps_the_open_planning_task_and_makes_it_relevant_again(self) -> None:
        ticket = _ticket()
        waiting = ticket.schedule_planning()
        _judged_done(ticket)
        assert irrelevance_reason(waiting) is not None

        _answer(ticket, WORK_ANYWAY)

        waiting.refresh_from_db()
        assert list(Task.objects.filter(ticket=ticket, status__in=Task.Status.active())) == [waiting]
        assert irrelevance_reason(waiting) is None

    def test_leave_it_parked_is_applied_and_starts_nothing(self) -> None:
        ticket = _parked_ticket()

        card = _answer(ticket, LEAVE_PARKED)

        ticket.refresh_from_db()
        assert card.applied_at is not None
        assert not ticket.due_now
        assert not Task.objects.filter(ticket=ticket).exists()


class TestTheNotWantedCardFacts(TestCase):
    def setUp(self) -> None:
        self.forge = use_due_label_forge(self)

    def _request(self) -> EscalationRequest:
        ticket = _ticket()
        Ticket.objects.filter(pk=ticket.pk).update(
            issue_url="https://gitlab.com/team/repo/-/work_items/39", short_description="Report exports"
        )
        ticket.refresh_from_db()
        record_closing_verdict(
            ticket,
            WantedVerdict(
                verdict="ALREADY_DONE",
                reason="a merged PR referencing repo#39 delivered it",
                evidence=("recommendation for work_items/39: disposition done",),
            ),
        )
        park_if_not_wanted(ticket)
        return EscalationRequest.objects.get(dedupe_marker=f"{TICKET_NOT_WANTED_CARD}{ticket.pk}")

    def test_each_emitted_choice_expedites_or_keeps_the_ticket_parked(self) -> None:
        request = self._request()
        task = request.task
        assert task is not None
        ticket = task.ticket
        task.claim(claimed_by="test-composer")
        record_result_envelope(
            task,
            {
                "escalation_card": {
                    "question": "Should the factory work on this ticket anyway?",
                    "why": "The original report may still need work.",
                }
            },
            phase=task.phase,
        )
        card = DeferredQuestion.objects.get(dedupe_marker=request.dedupe_marker)

        def check(label: str) -> None:
            assert card.apply_answer(label, resolved_via=DeferredQuestion.ResolvedVia.SLACK)
            assert apply_answered(question_ids=[card.pk]) == 1
            ticket.refresh_from_db()
            planning = ticket.tasks.filter(phase="planning")
            if label == WORK_ANYWAY:
                assert ticket.due_now
                assert planning.exists()
            elif label == LEAVE_PARKED:
                assert not ticket.due_now
                assert not planning.exists()
            else:
                pytest.fail(f"No parked ticket outcome for {label}")

        check_offered_choices(card, check)

    def test_the_facts_are_in_plain_words_with_no_code_or_link(self) -> None:
        checked = self._request().facts["checked"]

        assert checked[0].startswith("Still needed: already done, a merged")
        assert [fact for fact in checked if internal_shorthand(fact) or URL.search(fact)] == []

    def test_a_retried_request_carries_the_current_facts(self) -> None:
        request = self._request()
        Task.objects.filter(pk=request.task_id).update(status=Task.Status.COMPLETED)
        EscalationRequest.objects.filter(pk=request.pk).update(facts={"checked": ["ALREADY_DONE work_items/1"]})

        park_if_not_wanted(request.ticket)

        request.refresh_from_db()
        assert request.facts["checked"][0].startswith("Still needed: already done, a merged")

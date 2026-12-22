"""An agent's answer for the owner names its actor and rule, resumes the waiting task, and is never theirs."""

import dataclasses

import pytest
from django.test import TestCase

from teatree.core.answering.question_coordinator import matching_owner_basis
from teatree.core.modelkit.owner_action import ActionRequest, OwnerActionKind, action_marker
from teatree.core.modelkit.owner_decision import ADMIN_KEPT_DECISIONS, AdminDecision
from teatree.core.models import DeferredQuestion, Session, Task
from teatree.core.models.deferred_question import DeferredQuestionError
from teatree.core.models.task_handoff import RESUME_ANSWER_PREFIX, resume_on_answer
from tests._owner_channel import ARCHITECTURE_CARD as OWNER_CARD
from tests.factories import planned_ticket

_QUESTION = "Which test customer should the run use?"
_RULE = "The test customer list names exactly one customer for this lane."


def _parked(card: object = OWNER_CARD, *, marker: str = "") -> tuple[DeferredQuestion, Task]:
    ticket = planned_ticket()
    task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="coding")
    row = DeferredQuestion.record(_QUESTION, parked_task=task, card=card, dedupe_marker=marker, composed=True)
    return row, task


class TestADelegatedAnswer(TestCase):
    def test_it_resumes_the_parked_task_and_the_audit_names_the_agent_and_the_rule(self) -> None:
        row, task = _parked()

        delegated = row.apply_delegated("Yes", actor="ticket-12/coding", rule=_RULE, evidence={"customer": "first"})

        assert delegated is not None
        resumed = resume_on_answer(delegated, task)
        assert resumed is not None
        assert resumed.execution_reason.startswith(f"{RESUME_ANSWER_PREFIX} Yes.")
        audit = delegated.audits.get()
        assert (audit.action, audit.resolver_id, audit.note, audit.answer_text) == (
            "answered",
            "agent:ticket-12/coding",
            _RULE,
            "Yes",
        )
        row.refresh_from_db()
        assert row.resolved_via == DeferredQuestion.ResolvedVia.AGENT
        assert row.applied_at is None
        recorded = row.evidence["delegated"]
        assert (recorded["actor"], recorded["rule"], recorded["evidence"]) == (
            "ticket-12/coding",
            _RULE,
            {"customer": "first"},
        )
        assert recorded["applied_at"]

    def test_a_plain_agent_answer_still_resumes_nothing(self) -> None:
        row, task = _parked()

        answered = row.apply_answer("Yes", resolved_via=DeferredQuestion.ResolvedVia.AGENT)

        assert answered is not None
        assert resume_on_answer(answered, task) is None

    def test_with_no_parked_task_it_approves_no_step(self) -> None:
        ticket = planned_ticket()
        Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="coding")
        row = DeferredQuestion.record(_QUESTION, card=OWNER_CARD, task_session=Session.objects.create(ticket=ticket))

        delegated = row.apply_delegated("Yes", actor="coordinator", rule=_RULE, evidence={})

        assert delegated is not None
        assert resume_on_answer(delegated, None) is None
        assert ticket.tasks.count() == 1

    def test_an_empty_actor_stays_empty(self) -> None:
        row, _task = _parked()

        delegated = row.apply_delegated("Yes", actor="", rule=_RULE, evidence={})

        assert delegated is not None
        assert delegated.audits.get().resolver_id == ""
        assert delegated.evidence["delegated"]["actor"] == ""

    def test_a_card_already_settled_is_left_alone(self) -> None:
        row, _task = _parked()
        assert row.apply_answer("No", resolved_via=DeferredQuestion.ResolvedVia.SLACK) is not None

        assert row.apply_delegated("Yes", actor="coordinator", rule=_RULE, evidence={}) is None
        row.refresh_from_db()
        assert row.answer_text == "No"
        assert "delegated" not in row.evidence


class TestADelegatedAnswerIsRefused(TestCase):
    def test_on_a_card_the_owner_keeps_the_row_stays_pending(self) -> None:
        for decision in ADMIN_KEPT_DECISIONS:
            with self.subTest(decision=decision):
                row, task = _parked(dataclasses.replace(OWNER_CARD, decision=decision))

                with pytest.raises(DeferredQuestionError, match=decision.value):
                    row.apply_delegated("Yes", actor="coordinator", rule=_RULE, evidence={})

                row.refresh_from_db()
                assert row.is_pending
                assert not row.audits.exists()
                assert not task.child_tasks.exists()

    def test_on_a_row_recorded_before_cards_naming_a_decision_the_owner_keeps_the_row_stays_pending(self) -> None:
        for decision in ADMIN_KEPT_DECISIONS:
            with self.subTest(decision=decision):
                row, task = _parked()
                row.evidence = {"decision": decision.value, "checked": ["A checked fact."]}
                row.save(update_fields=["evidence"])

                with pytest.raises(DeferredQuestionError, match=decision.value):
                    row.apply_delegated("Yes", actor="coordinator", rule=_RULE, evidence={})

                row.refresh_from_db()
                assert row.is_pending
                assert not row.audits.exists()
                assert not task.child_tasks.exists()

    def test_on_an_action_card_the_row_stays_pending(self) -> None:
        action = ActionRequest(kind=OwnerActionKind.VOID, target="1", binding="digest")
        row, _task = _parked(dataclasses.replace(OWNER_CARD, action=action), marker=action_marker(action))

        with pytest.raises(DeferredQuestionError, match="action card"):
            row.apply_delegated("Yes", actor="coordinator", rule=_RULE, evidence={})

        row.refresh_from_db()
        assert row.is_pending
        assert not row.audits.exists()


class TestADelegatedAnswerIsNeverTheOwners(TestCase):
    def test_it_is_not_an_owner_answer_on_the_ticket_nor_a_basis_for_a_repeat(self) -> None:
        row, task = _parked()
        delegated = row.apply_delegated("Yes", actor="coordinator", rule=_RULE, evidence={})
        assert delegated is not None
        repeat = DeferredQuestion(
            question=_QUESTION,
            options_hash=row.options_hash,
            evidence=OWNER_CARD.to_evidence(),
            dedupe_marker=row.dedupe_marker,
        )

        assert not delegated.answered_on_owner_channel
        assert not DeferredQuestion.objects.owner_answers_on_ticket(task.ticket_id, AdminDecision.ARCHITECTURE).exists()
        assert matching_owner_basis(repeat) is None

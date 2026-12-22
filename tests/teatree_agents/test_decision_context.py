"""An admin's own answer is the owner's precedent from any surface; a session, a rule or a colleague's is not."""

from unittest.mock import MagicMock

from django.test import TestCase
from django.urls import reverse

from teatree.agents.decision_context import owner_answered
from teatree.core.models import DeferredQuestion, Session, Task, Ticket
from teatree.core.models.deferred_question import DeferredQuestionAudit
from teatree.core.operator_auth.dashboard_roles import DashRole
from teatree.loop.owner_card_answer import answer_cards_as_owner
from teatree.loop.question_binding import BoundAnswer, apply_bound_answer
from teatree.loop.question_binding_outcomes import TypedIn
from tests._owner_channel import OWNER_SLACK_ID
from tests.factories import planned_ticket
from tests.teatree_dash.signed_in import signed_in


def _card(requested_by: str = "") -> DeferredQuestion:
    ticket = planned_ticket(role=Ticket.Role.AUTHOR, state=Ticket.State.WORK_STARTED)
    Ticket.objects.filter(pk=ticket.pk).update(requested_by=requested_by)
    parked = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="coding")
    return DeferredQuestion.objects.create(
        question="Which store?", audience=DeferredQuestion.Audience.ADMIN_QUESTION, parked_task=parked
    )


def _answered_in_the_inbox(role: DashRole, handle: str, card: DeferredQuestion) -> DeferredQuestion:
    client = signed_in(handle, role)
    assert client.post(reverse("dash:inbox_answer", args=[card.pk]), {"answer": "the shared one"}).status_code == 302
    card.refresh_from_db()
    return card


class TestTheOwnersPrecedentIsCountedByPersonNotByTransport(TestCase):
    def test_an_admin_answering_on_the_dashboard_counts_as_the_owner(self) -> None:
        assert owner_answered(_answered_in_the_inbox(DashRole.ADMIN, "amy", _card()))

    def test_an_admin_answering_in_chat_still_counts(self) -> None:
        card = _card()
        backend = MagicMock()
        backend.user_id = OWNER_SLACK_ID

        assert apply_bound_answer(
            BoundAnswer(question=card, answer="the shared one", answered_by=OWNER_SLACK_ID, typed_in=TypedIn.CHAT),
            backend=backend,
        )

        card.refresh_from_db()
        assert owner_answered(card)

    def test_a_session_a_rule_and_a_colleague_answer_for_someone_else(self) -> None:
        by_session = _card()
        answer_cards_as_owner([by_session.pk], "the shared one")
        by_rule = _card()
        by_rule.apply_answer("the shared one", resolved_via=DeferredQuestion.ResolvedVia.POLICY)
        DeferredQuestionAudit.objects.create(question=by_rule, action="answered", resolver_id="grant:1")
        by_colleague = _answered_in_the_inbox(DashRole.COLLABORATOR, "bo", _card(requested_by="gitlab:bo"))

        answers = [DeferredQuestion.objects.get(pk=card.pk) for card in (by_session, by_rule)] + [by_colleague]

        assert [(card.answered_at is not None, owner_answered(card)) for card in answers] == [(True, False)] * 3

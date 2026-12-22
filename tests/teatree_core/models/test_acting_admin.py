"""The admin who answers a card acts for it: on the card, on its ticket, on its merge request, on the resumed task."""

from django.test import TestCase

from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.models import DeferredQuestion, PullRequest, Session, Task, Ticket
from teatree.core.models.acting_admin import acting_admin_for
from teatree.core.models.question_text import question_fingerprint
from teatree.loop.question_binding import BoundAnswer, apply_bound_answer
from teatree.loop.question_binding_outcomes import TypedIn
from teatree.types import card_marker
from tests._owner_channel import OWNER_CARD, register_slack_person
from tests.factories import planned_ticket

FIRST, SECOND = "U0FIRSTADMIN", "U0SECONDADMIN"


class TestTheAnsweringAdminActs(TestCase):
    def setUp(self) -> None:
        register_slack_person(FIRST, superuser=True)
        register_slack_person(SECOND, superuser=True)
        self.ticket = planned_ticket(role=Ticket.Role.AUTHOR, state=Ticket.State.WORK_STARTED)
        self.session = Session.objects.create(ticket=self.ticket, agent_id="coding")
        Task.objects.create(ticket=self.ticket, session=self.session, phase="shipping", status=Task.Status.COMPLETED)

    def _card(self, question: str) -> DeferredQuestion:
        return DeferredQuestion.record(
            question,
            card=OWNER_CARD,
            task_session=self.session,
            dedupe_marker=card_marker(AdminDecision.ARCHITECTURE, question_fingerprint(question)),
        )

    def _answer(self, card: DeferredQuestion, admin: str) -> None:
        assert apply_bound_answer(BoundAnswer(question=card, answer="Yes", answered_by=admin, typed_in=TypedIn.CHAT))
        card.refresh_from_db()
        self.ticket.refresh_from_db()

    def test_the_second_admin_is_on_the_card_the_ticket_the_merge_request_and_the_resumed_task(self) -> None:
        pr = PullRequest.objects.create(
            ticket=self.ticket, url="https://forge.example/team/repo/-/merge_requests/7", repo="team/repo", iid="7"
        )
        card = self._card("Should the factory publish the release notes by hand?")

        self._answer(card, SECOND)

        step = Task.objects.filter(ticket=self.ticket, status=Task.Status.PENDING).get()
        assert acting_admin_for(card) == f"slack:{SECOND}"
        assert acting_admin_for(self.ticket) == f"slack:{SECOND}"
        assert acting_admin_for(pr) == f"slack:{SECOND}"
        assert f"slack:{SECOND}" in step.execution_reason

    def test_the_admin_who_answers_the_next_card_acts_from_then_on(self) -> None:
        self._answer(self._card("Should the factory publish the release notes by hand?"), SECOND)

        self._answer(self._card("Should the factory squash the migrations first?"), FIRST)

        assert acting_admin_for(self.ticket) == f"slack:{FIRST}"

    def test_a_policy_answer_names_no_admin_and_leaves_the_ticket_as_it_was(self) -> None:
        self._answer(self._card("Should the factory publish the release notes by hand?"), SECOND)
        card = self._card("Should the factory squash the migrations first?")

        assert apply_bound_answer(
            BoundAnswer(question=card, answer="Yes", via=DeferredQuestion.ResolvedVia.POLICY, typed_in=TypedIn.TOOL),
            resume_task=False,
        )

        card.refresh_from_db()
        self.ticket.refresh_from_db()
        assert acting_admin_for(card) == ""
        assert acting_admin_for(self.ticket) == f"slack:{SECOND}"

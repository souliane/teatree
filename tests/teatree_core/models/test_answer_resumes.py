from django.test import TestCase

from teatree.core.modelkit.owner_decision import PLANNING_MARKER, AdminDecision
from teatree.core.models import DeferredQuestion, Session, Task
from teatree.core.models.answer_resumes import resume_as_the_answer_lands, task_an_answer_resumes
from tests.factories import planned_ticket


class TestWhatAnAnswerResumes(TestCase):
    def setUp(self) -> None:
        self.ticket = planned_ticket()

    def _task(self, phase: str) -> Task:
        session = Session.objects.create(ticket=self.ticket, agent_id=phase)
        return Task.objects.create(ticket=self.ticket, session=session, phase=phase, status=Task.Status.COMPLETED)

    def _card(
        self, marker: str, decision: AdminDecision = AdminDecision.ARCHITECTURE, **fields: object
    ) -> DeferredQuestion:
        return DeferredQuestion.objects.create(
            question="Which base?", dedupe_marker=marker, evidence={"decision": decision.value}, **fields
        )

    def test_a_parked_card_resumes_its_task_and_a_planning_card_its_tickets_newest_planning_run(self) -> None:
        parked = self._task("coding")
        self._task("planning")
        newest_planner = self._task("planning")
        session = Session.objects.create(ticket=self.ticket)

        resumed = [
            task_an_answer_resumes(self._card("needs-input:1:x", parked_task=parked)),
            task_an_answer_resumes(self._card(f"{PLANNING_MARKER}{self.ticket.pk}:base")),
            task_an_answer_resumes(self._card(f"{PLANNING_MARKER}unnamed:base", task_session=session)),
            task_an_answer_resumes(self._card(f"{PLANNING_MARKER}unnamed:other")),
        ]

        assert resumed == [parked, newest_planner, newest_planner, None]

    def test_a_planning_card_resumes_nothing_as_its_answer_lands(self) -> None:
        planner = self._task("planning")
        card = self._card(f"{PLANNING_MARKER}{self.ticket.pk}:base")

        assert resume_as_the_answer_lands(card, answer="main") is None
        assert not planner.child_tasks.exists()

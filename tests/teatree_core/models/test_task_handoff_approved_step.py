"""An owner answer on a card with no parked task opens one named task for the step it approves."""

from datetime import timedelta

from django.test import TestCase
from django.utils import timezone

from teatree.core.answering.appliers import apply_answered
from teatree.core.modelkit.answer_text import qualified_answer
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.modelkit.phases import COORDINATING_PHASE
from teatree.core.models import DeferredQuestion, Session, Task, Ticket
from teatree.core.models.question_text import question_fingerprint
from teatree.core.models.task_handoff import resume_on_answer
from teatree.types import card_marker
from teatree.utils.url_slug import SYNTHETIC_LOOP_UMBRELLA_URL
from tests._owner_channel import OWNER_CARD, answer_on_slack
from tests.factories import planned_ticket

QUESTION = "Should the factory publish the release notes by hand?"


class TestAnApprovedStepBecomesOwned(TestCase):
    def setUp(self) -> None:
        self.ticket = planned_ticket(role=Ticket.Role.AUTHOR, state=Ticket.State.WORK_STARTED)
        self.session = Session.objects.create(ticket=self.ticket, agent_id="coding")
        self.prior = Task.objects.create(
            ticket=self.ticket, session=self.session, phase="shipping", status=Task.Status.COMPLETED
        )

    def _agent_card(self, *, marker: str = "") -> DeferredQuestion:
        return DeferredQuestion.record(
            QUESTION,
            card=OWNER_CARD,
            task_session=self.session,
            dedupe_marker=marker or card_marker(AdminDecision.ARCHITECTURE, question_fingerprint(QUESTION)),
        )

    def _minted(self) -> list[Task]:
        return list(Task.objects.filter(ticket=self.ticket).exclude(pk=self.prior.pk))

    def test_answering_the_recommended_option_opens_exactly_one_named_task(self) -> None:
        card = self._agent_card()

        answer_on_slack(card, "Yes")
        card.refresh_from_db()
        repeat = DeferredQuestion.record(QUESTION, card=OWNER_CARD, dedupe_marker=card.dedupe_marker)

        (task,) = self._minted()
        assert task.phase == "shipping"
        assert task.status == Task.Status.PENDING
        assert task.execution_reason.startswith(f"Owner approved: {QUESTION} -> Yes: I go ahead.")
        assert repeat.pk == card.pk
        assert DeferredQuestion.objects.count() == 1

    def test_a_bare_label_opens_a_task_whose_reason_is_the_step_and_its_marker(self) -> None:
        card = self._agent_card()

        answer_on_slack(card, "Yes")

        (task,) = self._minted()
        assert task.execution_reason == f"Owner approved: {QUESTION} -> Yes: I go ahead.\nowner-approved:{card.pk}"

    def test_a_qualified_approval_opens_one_task_that_carries_the_owners_condition(self) -> None:
        card = self._agent_card()

        answer_on_slack(card, qualified_answer("Yes", "but only with a test record"))

        (task,) = self._minted()
        assert "but only with a test record" in task.execution_reason
        assert task.execution_reason.endswith(f"owner-approved:{card.pk}")

    def test_the_same_card_never_opens_a_second_task(self) -> None:
        card = self._agent_card()
        answer_on_slack(card, "Yes")
        card.refresh_from_db()

        again = resume_on_answer(card, None)

        assert again is not None
        assert len(self._minted()) == 1

    def test_wait_defers_an_approved_step_until_the_answer_can_be_applied(self) -> None:
        card = self._agent_card()
        deadline = timezone.now() + timedelta(hours=1)
        self.ticket.record_wait("Release window", until=deadline, set_by="operator")

        answer_on_slack(card, "Yes")

        card.refresh_from_db()
        assert card.answer_text == "Yes"
        assert card.applied_at is None
        assert self._minted() == []
        assert self.ticket.sessions.count() == 1

        assert self.ticket.release_wait(set_before=deadline)
        assert apply_answered(question_ids=(card.pk,)) == 1
        assert apply_answered(question_ids=(card.pk,)) == 0
        (task,) = self._minted()
        assert task.phase == "shipping"
        assert task.execution_reason.endswith(f"owner-approved:{card.pk}")

    def test_busy_phase_preserves_the_answer_and_replays_its_original_step(self) -> None:
        busy = Task.objects.create(ticket=self.ticket, session=self.session, phase="shipping")
        card = self._agent_card()

        answer_on_slack(card, qualified_answer("Yes", "with a sample document"))

        card.refresh_from_db()
        assert card.applied_at is None
        assert self._minted() == [busy]
        assert self.ticket.sessions.count() == 1

        Task.objects.filter(pk=busy.pk).update(status=Task.Status.COMPLETED)
        Task.objects.create(ticket=self.ticket, session=self.session, phase="planning", status=Task.Status.COMPLETED)
        assert apply_answered(question_ids=(card.pk,)) == 1
        task = self.ticket.tasks.get(execution_reason__endswith=f"owner-approved:{card.pk}")
        assert task.phase == "shipping"
        assert "with a sample document" in task.execution_reason

    def test_answering_a_declining_option_opens_no_task(self) -> None:
        answer_on_slack(self._agent_card(), "No")

        assert self._minted() == []

    def test_a_card_whose_producer_reads_its_own_answer_opens_no_task(self) -> None:
        answer_on_slack(self._agent_card(marker="backlog-sweep-folds-7"), "Yes")

        assert self._minted() == []

    def test_a_card_with_no_subject_ticket_opens_no_task(self) -> None:
        card = DeferredQuestion.record(
            QUESTION,
            card=OWNER_CARD,
            dedupe_marker=card_marker(AdminDecision.ARCHITECTURE, question_fingerprint(QUESTION)),
        )

        answer_on_slack(card, "Yes")

        assert Task.objects.count() == 1

    def test_a_card_on_a_conversation_the_owner_is_talking_in_opens_no_coordinating_task(self) -> None:
        coordinating = Task.objects.create(
            ticket=self.ticket, session=self.session, phase=COORDINATING_PHASE, status=Task.Status.COMPLETED
        )

        answer_on_slack(self._agent_card(), "Yes")

        assert [task.pk for task in self._minted()] == [coordinating.pk]

    def test_a_card_on_a_loops_schedule_row_opens_no_task(self) -> None:
        Ticket.objects.filter(pk=self.ticket.pk).update(issue_url="scanning-news://t3-teatree")

        answer_on_slack(self._agent_card(), "Yes")

        assert self._minted() == []

    def test_a_card_on_an_unfiled_owner_message_row_opens_no_build_task(self) -> None:
        Ticket.objects.filter(pk=self.ticket.pk).update(issue_url=f"{SYNTHETIC_LOOP_UMBRELLA_URL}#owner-message=97")

        answer_on_slack(self._agent_card(), "Yes")

        assert self._minted() == []

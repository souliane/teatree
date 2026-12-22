"""An ask names the conversation, the tasks, the escalation requests and the owner questions it led to."""

import json

from django.test import TestCase

from teatree.core.answering.escalation import record_request
from teatree.core.models import Session, Task, Ticket
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.ops.models.owner_ask import OwnerAsk
from teatree.utils.standing_conversation import standing_conversation_anchor
from tests._owner_ask_kit import asks, filed_ask, register_owner


def _conversation() -> Ticket:
    anchor = standing_conversation_anchor(overlay="t3-teatree", phase="answering", requester="UOWNER")
    return Ticket.objects.create(overlay="t3-teatree", issue_url=anchor)


def _task(ticket: Ticket, phase: str, parent: Task | None = None) -> Task:
    return Task.objects.create(
        ticket=ticket, session=Session.objects.create(ticket=ticket), phase=phase, parent_task=parent
    )


class TestAnAskNamesWhatItLedTo(TestCase):
    def setUp(self) -> None:
        register_owner()

    def _wired(self) -> tuple[OwnerAsk, Ticket, Task, Task, DeferredQuestion, DeferredQuestion]:
        ask = filed_ask()
        conversation = _conversation()
        root = _task(conversation, "answering")
        child = _task(conversation, "planning", parent=root)
        OwnerAsk.objects.filter(pk=ask.pk).update(ticket=conversation, task=root)
        escalation = record_request(child, kind="internal", message="Which repository holds the parser?")
        question = DeferredQuestion.record("Keep the old parser?", parked_task=child)
        return ask, conversation, root, child, escalation, question

    def test_show_lists_the_conversation_child_tasks_escalations_and_owner_questions(self) -> None:
        ask, conversation, root, child, escalation, question = self._wired()

        document = json.loads(asks("show", str(ask.pk), "--json")[1])
        shown = asks("show", str(ask.pk))[1]

        assert document["links"] == {
            "conversation_ticket": conversation.pk,
            "tasks": [root.pk, child.pk],
            "escalation_requests": [escalation.pk],
            "owner_questions": [question.pk],
        }
        assert f"conversation ticket {conversation.pk}" in shown
        assert f"escalation requests {escalation.pk}" in shown

    def test_the_links_are_read_from_durable_rows_so_a_fresh_process_finds_the_same_ones(self) -> None:
        ask, *_ = self._wired()

        first = json.loads(asks("show", str(ask.pk), "--json")[1])["links"]
        Task.objects.filter(pk__in=first["tasks"]).update(status=Task.Status.COMPLETED)

        assert json.loads(asks("show", str(ask.pk), "--json")[1])["links"] == first

    def test_an_ask_with_no_task_links_nothing(self) -> None:
        ask = filed_ask()

        links = json.loads(asks("show", str(ask.pk), "--json")[1])["links"]

        assert links == {"conversation_ticket": None, "tasks": [], "escalation_requests": [], "owner_questions": []}

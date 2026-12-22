"""A card dismissed by mistake is reopened through ``question_reopen``, with a record of who reopened it and why."""

from typing import Any
from unittest.mock import patch

import pytest
from asgiref.sync import async_to_sync
from django.test import TestCase
from mcp.server.mcpserver.exceptions import ToolError

from teatree.core.answering.question_dismissal import dismiss_each
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.models import DeferredQuestion, Session, Task, Ticket
from teatree.mcp.access import bridged_run_caller
from teatree.mcp.run_session import RunSession, serving_run
from teatree.mcp.server import build_server
from tests._owner_channel import owner_card
from tests.factories import planned_ticket
from tests.teatree_mcp._call_tool_result import structured

QUESTION = "Should we adopt the new dependency?"
REASON = "they dismissed it by mistake and wants to answer it"


def _ask(ticket: Ticket, marker: str) -> DeferredQuestion:
    return DeferredQuestion.record(
        QUESTION,
        card=owner_card(AdminDecision.ARCHITECTURE),
        composed=True,
        task_session=Session.objects.create(ticket=ticket),
        dedupe_marker=marker,
    )


def _run(ticket: Ticket, phase: str, **fields: object) -> Task:
    session = Session.objects.create(ticket=ticket, agent_id=phase)
    return Task.objects.create(ticket=ticket, session=session, phase=phase, status=Task.Status.CLAIMED, **fields)


class TestACardDismissedByMistakeIsReopened(TestCase):
    def setUp(self) -> None:
        with patch("teatree.mcp.server.get_all_overlays", return_value={}):
            self.server = build_server()
        self.ticket = planned_ticket()
        self.card = _ask(self.ticket, "first-producer:1")
        dismiss_each([self.card.pk], reason="not for me", resolver_id="local", direct_owner=True, dispatched=False)

    def _reopen(self, task: Task, question_id: int) -> Any:
        with serving_run(RunSession([], task.pk, caller_of=bridged_run_caller)):
            return structured(
                async_to_sync(self.server.call_tool)("question_reopen", {"question_id": question_id, "reason": REASON})
            )

    def test_the_admins_coordinator_reopens_it_and_its_answer_settles_the_next_repeat(self) -> None:
        coordinator = _run(planned_ticket(), "coordinating", slack_origin={"asker_level": "admin"})

        outcome = self._reopen(coordinator, self.card.pk)

        self.card.refresh_from_db()
        assert outcome == {"ok": True, "question_id": self.card.pk}
        assert self.card.is_pending
        audit = self.card.audits.get(action="reopened")
        assert (audit.note, audit.resolver_id) == (REASON, f"task:{coordinator.pk}")
        self.card.apply_answer("Yes", resolved_via=DeferredQuestion.ResolvedVia.SLACK)
        repeat = _ask(self.ticket, "second-producer:1")
        repeat.refresh_from_db()
        assert (repeat.status, repeat.answer_text) == (DeferredQuestion.STATUS_ANSWERED, "Yes")

    def test_a_card_that_was_answered_is_not_reopened(self) -> None:
        coordinator = _run(planned_ticket(), "coordinating", slack_origin={"asker_level": "admin"})
        answered = _ask(planned_ticket(), "other-producer:1")
        answered.apply_answer("Yes", resolved_via=DeferredQuestion.ResolvedVia.SLACK)

        assert self._reopen(coordinator, answered.pk) == {"ok": False, "question_id": answered.pk}
        assert not answered.audits.filter(action="reopened").exists()

    def test_a_run_that_is_not_the_admins_coordinator_is_refused(self) -> None:
        coding = _run(self.ticket, "coding")

        with pytest.raises(ToolError, match="only the admin's coordinator run"):
            self._reopen(coding, self.card.pk)

        self.card.refresh_from_db()
        assert self.card.status == DeferredQuestion.STATUS_DISMISSED

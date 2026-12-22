"""The admin's coordinator settles a question with ``question_dismiss``; a pending owner card stays the owner's."""

from typing import Any
from unittest.mock import patch

import pytest
from asgiref.sync import async_to_sync
from django.test import TestCase
from mcp.server.mcpserver.exceptions import ToolError

from teatree.core.asking.standing_question import capture_and_ask
from teatree.core.models import DeferredQuestion, Directive, Session, Task, Ticket
from teatree.loops.directive_loop.standing_answer import act_on_answer
from teatree.mcp.access import bridged_run_caller
from teatree.mcp.run_session import RunSession, serving_run
from teatree.mcp.server import build_server
from tests.factories import planned_ticket
from tests.teatree_mcp._call_tool_result import structured

EVIDENCE = "the merge request it asked about merged at 4f2a91c"


def _run(ticket: Ticket, phase: str, **fields: object) -> Task:
    session = Session.objects.create(ticket=ticket, agent_id=phase)
    return Task.objects.create(ticket=ticket, session=session, phase=phase, status=Task.Status.CLAIMED, **fields)


class TestTheCoordinatorSettlesAQuestion(TestCase):
    def setUp(self) -> None:
        with patch("teatree.mcp.server.get_all_overlays", return_value={}):
            self.server = build_server()
        self.coordinator = _run(planned_ticket(), "coordinating", slack_origin={"asker_level": "admin"})

    def _dismiss(self, task: Task, question_id: int) -> Any:
        with serving_run(RunSession([], task.pk, caller_of=bridged_run_caller)):
            return structured(
                async_to_sync(self.server.call_tool)(
                    "question_dismiss", {"question_id": question_id, "reason": EVIDENCE}
                )
            )

    def test_an_internal_question_is_dismissed_with_the_evidence_under_its_name(self) -> None:
        question = DeferredQuestion.record("Is the merge request still open?", options_hash="internal-check:1")

        outcome = self._dismiss(self.coordinator, question.pk)

        question.refresh_from_db()
        assert outcome == {"ok": True, "question_id": question.pk, "kept_for_owner": False}
        assert question.status == DeferredQuestion.STATUS_DISMISSED
        audit = question.audits.get(action="dismissed")
        assert (audit.dismissed_reason, audit.resolver_id) == (EVIDENCE, f"task:{self.coordinator.pk}")

    def test_his_pending_always_or_once_card_stays_his_and_his_words_wait(self) -> None:
        directive = capture_and_ask("never merge on a Friday", source=Directive.Source.CLI)
        card = directive.ratify_question

        outcome = self._dismiss(self.coordinator, card.pk)

        card.refresh_from_db()
        assert outcome == {"ok": False, "question_id": card.pk, "kept_for_owner": True}
        assert card.is_pending
        assert act_on_answer(directive) == "pending"
        directive.refresh_from_db()
        assert directive.state == Directive.State.CAPTURED

    def test_a_run_that_is_not_the_admins_coordinator_is_refused(self) -> None:
        question = DeferredQuestion.record("Is the merge request still open?", options_hash="internal-check:2")

        with pytest.raises(ToolError, match="only the admin's coordinator run"):
            self._dismiss(_run(planned_ticket(), "coding"), question.pk)

        question.refresh_from_db()
        assert question.is_pending

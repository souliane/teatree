from unittest.mock import patch

from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.models import DeferredQuestion
from teatree.core.notify_targets import Addressee
from teatree.mcp.agent_mailbox import MAILBOX_TOOLS
from tests.factories import TaskFactory, TicketFactory
from tests.teatree_mcp.test_http_transport import (
    _COLLEAGUE_EMAIL,
    _INITIALIZE,
    _assertion,
    _HttpCase,
    _in_slack,
    _result,
    _rpc,
)


class TestNetworkMailboxRoutes(_HttpCase):
    def test_https_points_to_registered_tools_for_peer_work_and_replies(self) -> None:
        assertion = _assertion(_COLLEAGUE_EMAIL)

        instructions = _result(self.post(_INITIALIZE, assertion))["instructions"]
        offered = {tool["name"] for tool in _result(self.post(_rpc("tools/list", {}), assertion))["tools"]}

        assert offered.isdisjoint(MAILBOX_TOOLS)
        for replacement in ("ticket_get", "task_list", "question_inbox", "question_answer"):
            assert replacement in offered
            assert replacement in instructions


def _tool(name: str, **arguments: object) -> dict[str, object]:
    return _rpc("tools/call", {"name": name, "arguments": arguments})


class TestNetworkQuestionDiscovery(_HttpCase):
    def test_routed_owner_card_can_be_answered_but_action_cards_stay_out_of_the_inbox(self) -> None:
        _in_slack("bo", "U-BO")
        ticket = TicketFactory(overlay="a", requested_by="gitlab:amy")
        card = DeferredQuestion.objects.create(
            question="Which layout should we use?",
            audience=DeferredQuestion.Audience.ADMIN_QUESTION,
            evidence={"decision": AdminDecision.PRODUCT_SCOPE},
            parked_task=TaskFactory(ticket=ticket),
        )
        action = DeferredQuestion.objects.create(
            question="Close this item?",
            audience=DeferredQuestion.Audience.ADMIN_QUESTION,
            evidence={
                "decision": AdminDecision.PRODUCT_SCOPE,
                "action": {"kind": "void", "target": "example", "binding": "example"},
            },
            parked_task=TaskFactory(ticket=ticket, phase="testing"),
        )
        overlay = self.overlay()
        overlay.planning_question_recipient = lambda _question, _ticket, _owner: Addressee("U-BO", is_owner=False)
        assertion = _assertion(_COLLEAGUE_EMAIL)

        with patch("teatree.core.notify_targets.all_overlays", return_value={"a": overlay}):
            inbox = _result(self.post(_tool("question_inbox"), assertion))
            [question] = inbox["structuredContent"]["result"]
            assert question["id"] == card.pk
            admin_inbox = _result(self.post(_tool("question_inbox"), _assertion()))
            assert action.pk not in {row["id"] for row in admin_inbox["structuredContent"]["result"]}
            reply = _result(
                self.post(_tool("question_answer", question_id=card.pk, text="Use the compact layout"), assertion)
            )

        assert reply["structuredContent"]["ok"]
        card.refresh_from_db()
        assert card.answer_text == "Use the compact layout"
        assert card.resolved_via == DeferredQuestion.ResolvedVia.PERSON

    def test_a_collaborator_discovers_and_answers_only_their_pending_questions(self) -> None:
        owned = DeferredQuestion.objects.create(
            question="Which way?",
            audience=DeferredQuestion.Audience.INTERNAL,
            parked_task=TaskFactory(ticket=TicketFactory(requested_by="gitlab:bo")),
        )
        DeferredQuestion.objects.create(
            question="Who decides?",
            audience=DeferredQuestion.Audience.INTERNAL,
            parked_task=TaskFactory(ticket=TicketFactory(requested_by="gitlab:amy")),
        )
        assertion = _assertion(_COLLEAGUE_EMAIL)

        listed = _result(self.post(_tool("question_inbox"), assertion))

        assert not listed.get("isError"), listed
        [question] = listed["structuredContent"]["result"]
        assert question["id"] == owned.pk
        reply = _result(self.post(_tool("question_answer", question_id=question["id"], text="Left"), assertion))
        assert reply["structuredContent"]["ok"]
        owned.refresh_from_db()
        assert owned.answer_text == "Left"

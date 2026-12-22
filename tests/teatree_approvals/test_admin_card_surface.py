"""One card of each factory-wide kind lands in the admin channel and nowhere else, and a tap is applied in one tick."""

from unittest.mock import MagicMock, patch

import pytest
from django.test import TestCase
from django.utils import timezone

from teatree.approvals import admin_merge_approval
from teatree.core import notify_targets, send_proxy
from teatree.core.answering.appliers import apply_answered
from teatree.core.intake import ticket_start_approval
from teatree.core.models import ConsolidatedMemory, DeferredQuestion, Ticket
from teatree.core.models.on_behalf_approval import OnBehalfApproval
from teatree.core.notify_question_drains import drain_unmirrored_deferred_questions
from teatree.loop.question_click import answer_from_click
from teatree.loops.dream import lesson_digest
from teatree.loops.dream.umbrella_ledger import GapSpec
from teatree.owner_asks import question_answers
from teatree.types import AdminCardKind
from tests._admin_merge_kit import recorded_merge_card
from tests._merge_chain_fixtures import planned_ticket
from tests.teatree_owner_asks.test_planning_questions import question_for

CHANNEL = "C-ADMIN"
ADMIN = "U0DEMOADMIN"
UMBRELLA = "https://gitlab.com/example-group/tooling/example-factory/-/issues/1"
MERGE_REQUEST = "https://gitlab.com/example-group/tooling/example-factory/-/merge_requests/957"
SLUG = "example-group/tooling/example-factory"


def _backend() -> MagicMock:
    backend = MagicMock()
    backend.user_id = ADMIN
    backend.open_dm.side_effect = lambda user: f"D-{user}"
    backend.post_message.side_effect = lambda **sent: {"ok": True, "ts": f"1700000000.{len(sent['text']):06d}"}
    backend.fetch_thread_replies.return_value = []
    backend.get_permalink.return_value = "https://slack.example/archives/C-ADMIN/p1700000000000001"
    return backend


@pytest.mark.dream_approval
class TestTheAdminCardSurface(TestCase):
    def setUp(self) -> None:
        self.enterContext(patch.object(notify_targets, "admin_card_channel", return_value=CHANNEL))
        self.enterContext(patch.object(send_proxy, "_safe_allowlist_check", return_value=True))
        monitor_ticket = Ticket.objects.create(
            overlay="t3-teatree", repos=["app"], short_description="Self-improve: pressure incident"
        )
        with patch("teatree.core.models.ticket_start_record._held", return_value="held"):
            assert (
                ticket_start_approval.start_or_ask(monitor_ticket, intent="Investigate the pressure incident")
                is not None
            )
        question_for(planned_ticket(Ticket.State.WORK_STARTED))
        recorded_merge_card(MERGE_REQUEST, slug=SLUG, pr_id=957, head="a" * 40, title="Wire the widget rollout")
        lesson = ConsolidatedMemory.record_cluster(
            cluster_key="alpha",
            rule="Read the file first.",
            source_files=[],
            member_count=1,
            max_member_weight=1,
            is_binding=False,
        )
        lesson.classify_core_gap()
        assert (
            lesson_digest.cleared(
                [GapSpec(gap_key="alpha", title="Read the file first", cluster_key="alpha")], UMBRELLA
            )
            == []
        )
        DeferredQuestion.objects.filter(composed_at__isnull=True).update(composed_at=timezone.now())

    def _card(self, kind: AdminCardKind) -> DeferredQuestion:
        return DeferredQuestion.objects.filter(dedupe_marker__startswith=kind).order_by("pk").first()

    def test_one_card_of_each_kind_lands_in_the_channel_and_none_in_a_private_chat(self) -> None:
        backend = _backend()

        delivered, total = drain_unmirrored_deferred_questions(user_id=ADMIN, backend=backend)

        assert (delivered, total) == (4, 4)
        assert {call.kwargs["channel"] for call in backend.post_message.call_args_list} == {CHANNEL}
        backend.open_dm.assert_not_called()
        cards = (AdminCardKind.START, AdminCardKind.PLANNING, AdminCardKind.MERGE_ASK, AdminCardKind.DREAM_LESSON)
        assert {self._card(kind).slack_channel for kind in cards} == {CHANNEL}

    def test_a_tap_on_merge_is_applied_within_one_tick(self) -> None:
        drain_unmirrored_deferred_questions(user_id=ADMIN, backend=_backend())
        card = self._card(AdminCardKind.MERGE_ASK)

        tap = {
            "type": "block_actions",
            "user": {"id": ADMIN},
            "channel": {"id": card.slack_channel},
            "message": {"ts": card.slack_ts},
            "actions": [
                {
                    "type": "button",
                    "action_id": "owner-question-option-1",
                    "value": "1",
                    "text": {"type": "plain_text", "text": "merge"},
                }
            ],
        }
        with patch.object(question_answers, "resolve_user_id", return_value=ADMIN):
            assert answer_from_click(tap, backend=_backend())
        apply_answered()

        assert OnBehalfApproval.has_unconsumed(f"{SLUG}!957", "approve")
        assert admin_merge_approval.admin_approval_at_head(SLUG, 957, "a" * 40) == f"slack:{ADMIN}"

"""An admin's order under a card stands for its kind of decision: the same and the next case are not asked again."""

from dataclasses import replace
from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from teatree.core.answering.standing_order import record_standing_order
from teatree.core.factory.parked_ticket_decision import parked_ticket_signals
from teatree.core.modelkit.task_failure_taxonomy import HALT_STAMP
from teatree.core.models import DeferredQuestion, Session, Task, Ticket
from teatree.core.models.owner_grant import OwnerGrant
from teatree.core.worktree.unshipped_work import escalate_unshipped_work_once
from teatree.loop.scanners.parked_ticket_question import ParkedTicketQuestionScanner
from teatree.loop.scanners.slack_dm_recorder import SlackDmRecorder
from teatree.utils.standing_conversation import standing_conversation_anchor
from tests._owner_channel import ARCHITECTURE_CARD, OWNER_SLACK_ID
from tests._thread_card_kit import CHANNEL, Backend
from tests.teatree_loop.slack_answer.test_card_thread_coordinator import _model_cycle

_ORDER = "look into it, then merge it or drop it"
_OVERLAY = "acme"


def _parked(overlay: str = _OVERLAY) -> Task:
    ticket = Ticket.objects.create(
        issue_url=f"https://example.com/issues/{Ticket.objects.count() + 1}",
        state=Ticket.State.WORK_STARTED,
        overlay=overlay,
    )
    session = Session.objects.create(overlay="test", ticket=ticket)
    task = Task.objects.create(ticket=ticket, session=session, status=Task.Status.FAILED, execution_reason=HALT_STAMP)
    Task.objects.filter(pk=task.pk).update(created_at=timezone.now() - timedelta(days=15))
    return task


def _standing_coordinator(overlay: str) -> Task:
    anchor = standing_conversation_anchor(overlay=overlay, phase="coordinating", requester=OWNER_SLACK_ID)
    ticket = Ticket.objects.create(issue_url=anchor, overlay=overlay)
    session = Session.objects.create(overlay=overlay, ticket=ticket)
    return Task.objects.create(ticket=ticket, session=session, phase="coordinating", status=Task.Status.COMPLETED)


def _ordered_card(root: str) -> DeferredQuestion:
    ParkedTicketQuestionScanner().scan()
    card = DeferredQuestion.owner_pending().get()
    assert card.mark_mirrored(channel=CHANNEL, slack_ts=root)
    backend = Backend(user_id=OWNER_SLACK_ID)
    reply = {"type": "message", "channel_type": "im", "ts": f"{root}1", "thread_ts": root}
    backend.message_meta[reply["ts"]] = {"ts": reply["ts"], "thread_ts": root}
    raw = {**reply, "user": OWNER_SLACK_ID, "channel": CHANNEL, "text": _ORDER}
    SlackDmRecorder(backend=backend, overlay=_OVERLAY).record_events([raw])
    _model_cycle(backend)
    card.refresh_from_db()
    assert (card.is_pending, card.answer_text) == (False, _ORDER)
    return card


class TestAnOrderUnderTheParkedTicketCard(TestCase):
    def test_the_same_tickets_are_never_asked_again(self) -> None:
        _parked()
        _ordered_card("370.1")

        ParkedTicketQuestionScanner().scan()
        ParkedTicketQuestionScanner().scan()

        assert DeferredQuestion.objects.count() == 1
        assert not DeferredQuestion.owner_pending().exists()
        assert not parked_ticket_signals().signals
        [order] = OwnerGrant.objects.filter(subject__startswith=f"decision:{_OVERLAY}:")
        assert order.quote == _ORDER

    def test_a_newly_parked_ticket_goes_to_the_coordinator_with_the_order_and_raises_no_card(self) -> None:
        _parked()
        _ordered_card("371.1")
        newcomer = _parked()

        ParkedTicketQuestionScanner().scan()
        ParkedTicketQuestionScanner().scan()

        assert not DeferredQuestion.owner_pending().exists()
        [handed] = Task.objects.filter(phase="coordinating", execution_reason__contains=f"[{newcomer.ticket_id}, ")
        assert _ORDER in handed.execution_reason
        assert "exists on no remote" in handed.execution_reason
        assert not parked_ticket_signals().signals

    def test_an_order_another_hand_over_is_carrying_records_no_second_standing_order(self) -> None:
        _parked()
        with patch("teatree.loop.slack_answer.card_discussion.hand_card_order", return_value=None):
            _ordered_card("374.1")

        assert not OwnerGrant.objects.exists()

    def test_work_that_exists_on_no_remote_is_still_asked(self) -> None:
        task = _parked()
        _ordered_card("372.1")

        escalate_unshipped_work_once(task.ticket, paths=["/work/unsaved"])

        [asked] = DeferredQuestion.owner_pending()
        assert "unfinished work" in asked.question

    def test_the_order_given_in_one_overlay_does_not_settle_a_card_of_another(self) -> None:
        _parked()
        _ordered_card("373.1")
        _parked(overlay="globex")
        _standing_coordinator("globex")

        ParkedTicketQuestionScanner().scan()

        [asked] = DeferredQuestion.owner_pending()
        assert asked.evidence["private_context"]["overlay"] == "globex"
        assert not Task.objects.filter(phase="coordinating", execution_reason__contains="standing").exists()


class TestOnlyAParkedTicketsCardMakesAStandingOrder(TestCase):
    def test_a_reply_under_another_card_with_no_task_records_no_standing_order(self) -> None:
        card = replace(ARCHITECTURE_CARD, repeat_key="widget-cleanup")
        row = DeferredQuestion.record(
            "Should I clean up the widgets?",
            dedupe_marker="widgets:1",
            card=card,
            private_context={"overlay": _OVERLAY},
        )

        assert record_standing_order(row, quote=_ORDER, source="slack", recorded_by="test") is None
        assert not OwnerGrant.objects.exists()


class TestOneCardPerDecisionKindAndSubject(TestCase):
    def test_a_reworded_raise_of_the_same_kind_and_subject_is_the_same_card(self) -> None:
        card = replace(ARCHITECTURE_CARD, repeat_key="widget-cleanup")

        first = DeferredQuestion.record("Should I clean up the widgets?", dedupe_marker="widgets:1", card=card)
        second = DeferredQuestion.record("May I tidy the widgets away?", dedupe_marker="widgets:1", card=card)

        assert first.pk == second.pk
        assert DeferredQuestion.owner_pending().count() == 1

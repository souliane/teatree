# test-path: cross-cutting — drives the Slack answer loop through core models and its sibling card helpers.
"""A card's Slack thread stays a conversation: an admin's later words there reach the work, never a refusal."""

import inspect
from pathlib import Path

from django.test import TestCase

import teatree
from teatree.core.modelkit.phases import COORDINATING_PHASE
from teatree.core.models import DeferredQuestion, PendingChatInjection, Task
from teatree.loop.question_binding import CLOSED_CARD_STOPS, CardThreadStop
from teatree.loop.slack_answer import cycle
from tests._owner_channel import OWNER_SLACK_ID
from tests._thread_card_kit import Backend, open_card, owner_event, run_cycle

_REFUSALS = ("reply to a current card", "no longer waiting")


def _refusals(backend: Backend) -> list[str]:
    return [text for _channel, _ts, text in backend.replies if any(word in text for word in _REFUSALS)]


def _answered(ts: str) -> DeferredQuestion:
    card = open_card(ts)
    card.apply_answer("Approve", resolved_via=DeferredQuestion.ResolvedVia.SLACK)
    return card


class TestAnAdminWritesAgainInAnAnsweredCardsThread(TestCase):
    def test_his_second_message_reaches_the_coordinator_and_the_card_keeps_its_answer(self) -> None:
        card = _answered("910.1")
        backend = Backend(user_id=OWNER_SLACK_ID)
        backend.message_meta["910.2"] = {"ts": "910.2", "thread_ts": "910.1"}
        backend.thread_replies["910.1"] = [{"ts": "910.1"}]
        reply = owner_event(backend, ts="910.2", root="910.1", text="And tell the reviewer too")
        assert reply is not None

        report = run_cycle(backend)

        card.refresh_from_db()
        reply.refresh_from_db()
        assert card.answer_text == "Approve"
        assert _refusals(backend) == []
        assert report.dispatched == 1
        assert reply.answer_kind == PendingChatInjection.AnswerKind.DELEGATED
        assert Task.objects.filter(phase=COORDINATING_PHASE).exists()

    def test_naming_the_answered_card_by_number_is_delivered_not_refused(self) -> None:
        card = _answered("920.1")
        backend = Backend(user_id=OWNER_SLACK_ID)
        backend.message_meta["920.2"] = {"ts": "920.2", "thread_ts": "920.1"}
        backend.thread_replies["920.1"] = [{"ts": "920.1"}]
        reply = owner_event(backend, ts="920.2", root="920.1", text=f"#{card.pk} one more thing: keep the old branch")
        assert reply is not None

        report = run_cycle(backend)

        assert _refusals(backend) == []
        assert report.dispatched == 1
        assert Task.objects.filter(phase=COORDINATING_PHASE).exists()


class TestEveryCardStopIsDelivered(TestCase):
    def test_each_stop_is_either_an_open_card_discussion_or_a_closed_card_follow_up(self) -> None:
        assert set(CardThreadStop) == {CardThreadStop.OPTIONS_ONLY, *CLOSED_CARD_STOPS}

    def test_the_admin_turn_routes_closed_card_stops_instead_of_refusing_them(self) -> None:
        source = inspect.getsource(cycle._admin_turn)
        assert "route_closed_card_reply" in source

    def test_no_module_refuses_a_card_thread_message(self) -> None:
        root = Path(teatree.__file__).parent
        offenders = [
            str(path.relative_to(root))
            for path in root.rglob("*.py")
            if "reply to a current card" in path.read_text(encoding="utf-8").lower()
        ]
        assert offenders == []

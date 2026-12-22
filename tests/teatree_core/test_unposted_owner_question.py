"""An owner question whose Slack post returned no timestamp is not delivered, bound, reminded or decided."""

import datetime as dt
from unittest.mock import MagicMock

import pytest
from django.utils import timezone

from teatree.core.modelkit.card_subject import CardSubject
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.modelkit.question_card import CardOption, QuestionCard
from teatree.core.models import DeferredQuestion, DmContext, PendingChatInjection
from teatree.core.notify_question_drains import drain_unmirrored_deferred_questions
from teatree.loop.question_binding import bind_reply
from teatree.loop.question_drain import MAX_ESCALATIONS, drain_pending_questions

pytestmark = pytest.mark.django_db

_OWNER = "U0DEMOOWNER"
_CHANNEL = "D0DEMOOWNER"


def _unposted_card() -> DeferredQuestion:
    card = QuestionCard(
        decision=AdminDecision.ARCHITECTURE,
        checked=("No standing answer covers it.",),
        blocker="Only the owner can choose.",
        why="The answer changes what the factory does next.",
        options=(CardOption("Approve once", "I skip it.", recommended=True), CardOption("Not now", "I wait.")),
        about=CardSubject.factory("The browser test of this change"),
    )
    return DeferredQuestion.record("May I skip the browser test once?", card=card, composed=True)


def _backend(post: dict[str, object]) -> MagicMock:
    backend = MagicMock()
    backend.user_id = _OWNER
    backend.post_message.return_value = post
    backend.open_dm.return_value = _CHANNEL
    backend.get_permalink.return_value = "https://acme.slack.example/archives/D0DEMOOWNER/p1800000100000100"
    backend.configure_mock(**{"route_token": "self", "_is_self_dm.return_value": True})
    return backend


class TestAPostWithoutATimestampIsNotDelivered:
    def test_the_card_stays_unposted_and_the_next_tick_posts_it_again(self) -> None:
        row = _unposted_card()

        drain_unmirrored_deferred_questions(backend=_backend({"ok": True}), user_id=_OWNER)
        row.refresh_from_db()
        assert row.slack_ts == ""

        drain_unmirrored_deferred_questions(
            backend=_backend({"ok": True, "ts": "1800000100.000100", "channel": _CHANNEL}), user_id=_OWNER
        )
        row.refresh_from_db()
        assert row.slack_ts == "1800000100.000100"

    def test_a_top_level_reply_binds_nothing_while_the_only_pending_card_is_unposted(self) -> None:
        row = _unposted_card()
        reply = PendingChatInjection.record(
            channel=_CHANNEL, slack_ts="1800000200.000100", text="skip", context=DmContext(user_id=_OWNER)
        )
        assert reply is not None

        assert bind_reply(reply, reader=lambda _text: None, backend=_backend({"ok": True})) is None
        row.refresh_from_db()
        assert row.is_pending

    def test_the_age_backstop_never_decides_it_by_default(self) -> None:
        row = _unposted_card()
        long_ago = timezone.now() - dt.timedelta(days=90)
        DeferredQuestion.objects.filter(pk=row.pk).update(
            created_at=long_ago, escalated_at=long_ago, escalation_count=MAX_ESCALATIONS
        )

        report = drain_pending_questions()

        row.refresh_from_db()
        assert row.is_pending
        assert report.drained == 0

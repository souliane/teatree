"""A card without a Slack thread is a warning only where the instance has a chat to show it in."""

import datetime as dt
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from teatree.core.backend_factory import OwnerMessagingTransport
from teatree.core.factory import unmirrored_owner_cards
from teatree.core.models.deferred_question import DeferredQuestion


class TestACardWithoutASlackThread(TestCase):
    def setUp(self) -> None:
        card = DeferredQuestion.objects.create(
            question="Which price is right?", audience=DeferredQuestion.Audience.ADMIN_QUESTION
        )
        DeferredQuestion.objects.filter(pk=card.pk).update(created_at=timezone.now() - dt.timedelta(minutes=5))

    def _kinds(self, *, chat: bool) -> list[str]:
        with (
            patch.object(OwnerMessagingTransport, "chat_is_set_up", return_value=chat),
            patch.object(unmirrored_owner_cards, "night_hold_now", return_value=False),
        ):
            return [signal.kind for signal in unmirrored_owner_cards.unmirrored_owner_card_signals().signals]

    def test_with_a_chat_it_is_late(self) -> None:
        assert self._kinds(chat=True) == ["unmirrored_owner_card"]

    def test_without_a_chat_the_dashboard_is_where_it_belongs(self) -> None:
        assert self._kinds(chat=False) == []

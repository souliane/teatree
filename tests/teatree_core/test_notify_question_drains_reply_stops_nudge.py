"""A card's nudge stops once its addressee replies in its thread, the colleague it was routed to included."""

import datetime as dt
from collections.abc import Iterator
from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.core import notify as notify_module
from teatree.core.models import PendingChatInjection
from teatree.core.notify_question_drains import reask_escalated_questions
from tests._owner_channel import colleague_routed
from tests.teatree_core.test_notify_question_drains_quiet_hours import _at, _backend, _mirrored, _paris

_NOON = _paris("2026-10-12", 12, 0)

pytestmark = pytest.mark.real_quiet_hours


@pytest.fixture(autouse=True)
def _routed_to_one_colleague() -> Iterator[None]:
    with colleague_routed():
        yield


class TestAReplyInTheCardThreadStopsItsNudge(TestCase):
    def _nudges(self) -> int:
        backend = _backend()
        with _at(_NOON), patch.object(notify_module, "messaging_from_overlay", return_value=backend):
            reask_escalated_questions(user_id="U0DEMOOWNER", backend=backend, now=_NOON)
        return backend.post_message.call_count

    def test_with_no_reply_the_card_is_nudged(self) -> None:
        _mirrored(_NOON)

        assert self._nudges() == 1

    def test_the_colleague_s_reply_stops_it(self) -> None:
        card = _mirrored(_NOON)
        PendingChatInjection.objects.create(
            channel=card.slack_channel,
            slack_ts=f"{(_NOON - dt.timedelta(hours=1)).timestamp():.6f}",
            thread_ts=card.slack_ts,
            user_id="U0COLLEAGUE",
            text="which ticket is this about?",
        )

        assert self._nudges() == 0

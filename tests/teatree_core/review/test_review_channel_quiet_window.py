"""The review-thread quiet window starts with the latest message from the owner or factory."""

import datetime as dt
from typing import cast

from teatree.core.review.review_channel import QUIET_WINDOW, quiet_until


def _at(epoch: float) -> dt.datetime:
    return dt.datetime.fromtimestamp(epoch, tz=dt.UTC)


class TestThreadQuietWindow:
    def test_the_request_itself_opens_the_quiet_window(self) -> None:
        assert quiet_until([], root="1000", owner="UOWNER") == _at(1000) + QUIET_WINDOW

    def test_our_latest_reminder_is_the_last_ping(self) -> None:
        replies = [{"ts": "1000", "user": "UOWNER"}, {"ts": "3000", "bot_id": "B1", "text": "could you please"}]

        assert quiet_until(replies, root="1000", owner="UOWNER") == _at(3000) + QUIET_WINDOW

    def test_a_colleague_reply_or_reaction_does_not_push_the_reminder_back(self) -> None:
        replies = [
            {"ts": "1000", "user": "UOWNER", "reactions": [{"name": "eyes", "users": ["UPEER001"], "count": 1}]},
            {"ts": "5000", "user": "UPEER001", "text": "looking"},
        ]

        assert quiet_until(replies, root="1000", owner="UOWNER") == _at(1000) + QUIET_WINDOW

    def test_unreadable_messages_and_timestamps_do_not_set_a_quiet_window(self) -> None:
        replies = cast("list[dict[str, object]]", ["unreadable", {"ts": 3}, {"ts": "bad", "bot_id": "B1"}])

        assert quiet_until(replies, root="bad", owner="UOWNER") is None

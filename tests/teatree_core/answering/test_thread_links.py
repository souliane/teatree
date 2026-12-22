"""A thread names its subject, the factory's root post and the replying admin's own earlier words, nothing else."""

import pytest

from teatree.core.answering.thread_links import ThreadUnreadError, links_given_before
from teatree.core.models import DeferredQuestion
from teatree.types import RawAPIDict
from tests.factories import SessionFactory, TicketFactory

pytestmark = pytest.mark.django_db

ISSUE = "https://gitlab.com/team/repo/-/issues/{}"
FACTORY_BOT = "BFACTORY"


class _Reader:
    def __init__(self, messages: list[RawAPIDict], *, identity_known: bool = True) -> None:
        self.messages = messages
        self.identity_known = identity_known

    def fetch_thread_replies(self, *, channel: str, thread_ts: str) -> list[RawAPIDict]:
        _ = (channel, thread_ts)
        return self.messages

    def is_own_message(self, message: RawAPIDict) -> bool:
        return self.identity_known and message.get("bot_id") == FACTORY_BOT


def _links(messages: list[RawAPIDict], *, thread_ts: str = "1.0", identity_known: bool = True) -> list[str]:
    reader = _Reader(messages, identity_known=identity_known)
    return links_given_before(reader, channel="D1", thread_ts=thread_ts, before_ts="5.0", sender="U1")


class TestTheLinksAThreadGivesBeforeAMessage:
    def test_the_factory_root_post_and_the_admin_link_and_a_colleague_or_another_factory_post_does_not(self) -> None:
        messages = [
            {"ts": "1.0", "bot_id": FACTORY_BOT, "text": f"filed <{ISSUE.format(1)}>"},
            {"ts": "2.0", "user": "U1", "text": f"and {ISSUE.format(2)}"},
            {"ts": "3.0", "user": "U9", "text": f"see <{ISSUE.format(3)}>"},
            {"ts": "4.0", "bot_id": FACTORY_BOT, "text": f"also <{ISSUE.format(5)}>"},
            {"ts": "6.0", "bot_id": FACTORY_BOT, "text": f"later <{ISSUE.format(4)}>"},
        ]

        assert _links(messages) == [ISSUE.format(1), ISSUE.format(2)]

    def test_a_quoted_block_in_the_factory_root_post_names_nothing(self) -> None:
        root = {"ts": "1.0", "bot_id": FACTORY_BOT, "text": f"filed <{ISSUE.format(1)}>\n> relayed <{ISSUE.format(2)}>"}

        assert _links([root]) == [ISSUE.format(1)]

    def test_the_ticket_of_the_threads_card_is_named_first(self) -> None:
        ticket = TicketFactory(issue_url=ISSUE.format(7))
        DeferredQuestion.objects.create(
            question="Start it?", slack_ts="1.0", slack_channel="D1", task_session=SessionFactory(ticket=ticket)
        )
        root = {"ts": "1.0", "bot_id": FACTORY_BOT, "text": f"about <{ISSUE.format(1)}>"}

        assert _links([root]) == [ISSUE.format(7), ISSUE.format(1)]

    def test_another_bots_link_names_nothing(self) -> None:
        assert _links([{"ts": "1.0", "bot_id": "BOTHER", "user": "U7", "text": f"<{ISSUE.format(1)}>"}]) == []

    def test_an_edited_or_system_message_names_nothing(self) -> None:
        messages = [
            {"ts": "1.0", "bot_id": FACTORY_BOT, "text": ISSUE.format(1), "edited": {"user": "U9", "ts": "4.0"}},
            {"ts": "2.0", "user": "U1", "text": ISSUE.format(2), "edited": {"user": "U1", "ts": "4.0"}},
            {"ts": "3.0", "bot_id": FACTORY_BOT, "subtype": "bot_message", "text": ISSUE.format(3)},
        ]

        assert _links(messages) == []

    def test_a_link_the_admin_only_quoted_names_nothing(self) -> None:
        assert _links([{"ts": "1.0", "user": "U1", "text": f"> {ISSUE.format(1)}"}]) == []

    def test_an_unreadable_factory_identity_counts_no_bot_link(self) -> None:
        messages = [{"ts": "1.0", "bot_id": FACTORY_BOT, "text": ISSUE.format(1)}]

        assert _links(messages, identity_known=False) == []

    def test_a_message_outside_a_thread_reads_nothing(self) -> None:
        assert links_given_before(None, channel="D1", thread_ts="", before_ts="5.0", sender="U1") == []
        assert _links([{"ts": "1.0", "bot_id": FACTORY_BOT, "text": ISSUE.format(1)}], thread_ts="5.0") == []

    def test_a_thread_with_no_reader_or_a_failed_read_raises(self) -> None:
        with pytest.raises(ThreadUnreadError):
            links_given_before(None, channel="D1", thread_ts="1.0", before_ts="5.0", sender="U1")

        class _Broken(_Reader):
            def fetch_thread_replies(self, *, channel: str, thread_ts: str) -> list[RawAPIDict]:
                msg = f"{channel} {thread_ts} not_in_channel"
                raise RuntimeError(msg)

        with pytest.raises(ThreadUnreadError, match="could not be read"):
            links_given_before(_Broken([]), channel="D1", thread_ts="1.0", before_ts="5.0", sender="U1")

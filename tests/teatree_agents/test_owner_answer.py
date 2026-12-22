"""Which Slack token carries a coordinator's answer: an admin's thread keeps its route, anyone else gets the bot."""

from unittest.mock import patch

from django.test import TestCase

from teatree.agents.owner_answer import post_owner_answer
from teatree.backends.slack.bot import SlackBotBackend
from teatree.core.models import Session, Task, Ticket
from teatree.types import AskerLevel, RawAPIDict

BOT_TOKEN = "xoxb-not-a-real-bot-token"
ADMIN_USER_TOKEN = "xoxp-not-a-real-user-token"
CHANNEL = "C0COLLEAGUES"


class _SlackTransport:
    def __init__(self, *, posted: RawAPIDict, bot_user_id: str = "", permalink: str = "") -> None:
        self.posted = posted
        self.bot_user_id = bot_user_id
        self.permalink = permalink
        self.posts: list[tuple[str, str, RawAPIDict]] = []

    def post(self, method: str, *, token: str, json: RawAPIDict, idempotent: bool = True) -> RawAPIDict:
        del idempotent
        self.posts.append((method, token, json))
        return self.posted

    def post_with_header(self, method: str, *, token: str, json: RawAPIDict, header: str) -> tuple[RawAPIDict, str]:
        del method, token, json, header
        return {"ok": True, "user_id": self.bot_user_id, "bot_id": "B0FACTORY"}, ""

    def get(self, method: str, *, token: str, params: dict[str, str | int]) -> RawAPIDict:
        del token, params
        if method == "chat.getPermalink" and self.permalink:
            return {"ok": True, "permalink": self.permalink}
        return {"ok": False, "error": "ratelimited"}


def _coordinating_task(level: str) -> Task:
    ticket = Ticket.objects.create(overlay="t3-teatree")
    return Task.objects.create(
        ticket=ticket,
        session=Session.objects.create(ticket=ticket, overlay="t3-teatree"),
        phase="coordinating",
        slack_origin={"channel": CHANNEL, "slack_ts": "1794996000.000100", "asker_level": level},
    )


class TestTheTokenAnAnswerGoesOutUnder(TestCase):
    def _answer(self, level: str, *, posted: RawAPIDict | None = None) -> tuple[bool, _SlackTransport]:
        backend = SlackBotBackend(bot_token=BOT_TOKEN, user_token=ADMIN_USER_TOKEN, user_id="U0ADMIN")
        transport = _SlackTransport(posted=posted or {"ok": True, "ts": "1794996099.000100"})
        with (
            patch.object(backend, "_http", transport),
            patch("teatree.core.backend_factory.messaging_from_overlay", return_value=backend),
        ):
            sent = post_owner_answer(_coordinating_task(level), "Your merge request is waiting for CI.")
        return sent, transport

    def test_a_colleagues_answer_is_posted_with_the_bot_token_only(self) -> None:
        sent, transport = self._answer(AskerLevel.COLLEAGUE)

        assert sent
        assert [(method, token) for method, token, _payload in transport.posts] == [("chat.postMessage", BOT_TOKEN)]
        assert transport.posts[0][2]["thread_ts"] == "1794996000.000100"

    def test_an_admins_answer_keeps_the_route_it_had(self) -> None:
        sent, transport = self._answer(AskerLevel.ADMIN)

        assert sent
        assert [(method, token) for method, token, _payload in transport.posts] == [
            ("chat.postMessage", ADMIN_USER_TOKEN)
        ]

    def test_a_channel_the_bot_cannot_post_in_falls_back_to_the_card_path(self) -> None:
        sent, transport = self._answer(AskerLevel.COLLEAGUE, posted={"ok": False, "error": "not_in_channel"})

        assert not sent
        assert {token for _method, token, _payload in transport.posts} == {BOT_TOKEN}

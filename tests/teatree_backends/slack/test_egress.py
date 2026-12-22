"""One wire function adds every Slack reaction, and it never repeats what the message already says.

Only Slack's HTTP boundary is faked; it answers per token as Slack does. The real backend, its token
routing, the reaction judge and the presence decision run for real.
"""

import copy
from dataclasses import dataclass, field
from typing import cast
from unittest.mock import patch

import httpx
from django.test import TestCase

from teatree.backends.slack import http as slack_http
from teatree.backends.slack import reactions as slack_reactions
from teatree.backends.slack.bot import SlackBotBackend
from teatree.core.models import PendingChatInjection
from teatree.types import RawAPIDict

CHANNEL = "C0TEAM00001"
OWNER_DM = "D0SELF"
TS = "1794598000.000100"
IDENTITIES = {"Bearer xoxb-bot": "U0FACTORYBOT", "Bearer xoxp-user": "U0ADMIN"}


@dataclass
class FakeSlackWire:
    message: RawAPIDict = field(default_factory=lambda: {"type": "message", "user": "U0ADMIN", "ts": TS})
    added: list[tuple[str, str]] = field(default_factory=list)
    read_error: str = ""

    def __call__(self, url: str, **kwargs: object) -> httpx.Response:
        method = url.rsplit("/", 1)[-1]
        caller = IDENTITIES[cast("dict[str, str]", kwargs["headers"])["Authorization"]]
        body: RawAPIDict = {"ok": True}
        if method == "auth.test":
            body = {"ok": True, "user_id": caller}
        elif method == "reactions.get":
            body = {"ok": False, "error": self.read_error} if self.read_error else {"ok": True, "message": self.read()}
        elif method == "reactions.add":
            payload = cast("dict[str, str]", kwargs.get("json") or kwargs.get("data") or {})
            self.added.append((payload["name"], caller))
            self.message.setdefault("reactions", []).append({"name": payload["name"], "users": [caller]})
        return httpx.Response(200, json=body, request=httpx.Request("POST", url))

    def read(self) -> RawAPIDict:
        return copy.deepcopy(self.message)

    def holding(self, emoji: str, *users: str) -> None:
        self.message.setdefault("reactions", []).append({"name": emoji, "users": list(users)})


class _WireTest(TestCase):
    def setUp(self) -> None:
        self.wire = FakeSlackWire()
        self.enterContext(patch.object(slack_http.httpx, "post", self.wire))
        self.enterContext(patch.object(slack_http.httpx, "get", self.wire))
        self.backend = SlackBotBackend(
            bot_token="xoxb-bot", user_token="xoxp-user", user_id="U0ADMIN", dm_channel_id=OWNER_DM
        )


class TestTheFactorysOwnClaim(_WireTest):
    def test_a_colleagues_eyes_does_not_stop_the_factorys_own(self) -> None:
        self.wire.holding("eyes", "U0COLLEAGUE")

        self.backend.react(channel=CHANNEL, ts=TS, emoji="eyes")

        assert [emoji for emoji, _by in self.wire.added] == ["eyes"]

    def test_eyes_the_factory_already_holds_under_either_identity_is_not_added_again(self) -> None:
        for identity in ("U0FACTORYBOT", "U0ADMIN"):
            with self.subTest(identity):
                self.wire.message["reactions"] = [{"name": "eyes", "users": [identity]}]

                response = self.backend.react(channel=CHANNEL, ts=TS, emoji="eyes")

                assert response == {"ok": False, "error": "already_reacted"}
                assert self.wire.added == []

    def test_an_unreadable_message_still_gets_the_factorys_own_claim(self) -> None:
        self.wire.read_error = "ratelimited"

        self.backend.react(channel=CHANNEL, ts=TS, emoji="eyes")

        assert [emoji for emoji, _by in self.wire.added] == ["eyes"]


class TestTheDoneAcknowledgementInTheAdminsDm(_WireTest):
    def setUp(self) -> None:
        super().setUp()
        PendingChatInjection.objects.create(channel=OWNER_DM, slack_ts=TS, user_id="U0ADMIN", text="do it")

    def test_a_check_anyone_already_put_is_not_repeated(self) -> None:
        self.wire.holding("white_check_mark", "U0ADMIN")

        response = self.backend.react(channel=OWNER_DM, ts=TS, emoji="white_check_mark")

        assert response == {"ok": False, "error": "already_reacted"}
        assert self.wire.added == []

    def test_a_check_nobody_put_is_added_once(self) -> None:
        self.backend.react(channel=OWNER_DM, ts=TS, emoji="white_check_mark")
        self.backend.react(channel=OWNER_DM, ts=TS, emoji="white_check_mark")

        assert [emoji for emoji, _by in self.wire.added] == ["white_check_mark"]

    def test_an_unreadable_message_gets_no_check(self) -> None:
        self.wire.read_error = "ratelimited"

        response = self.backend.react(channel=OWNER_DM, ts=TS, emoji="white_check_mark")

        assert response["ok"] is False
        assert "ratelimited" in str(response["error"])
        assert self.wire.added == []


class TestTheTransitionReaction(_WireTest):
    def test_a_merged_mark_a_colleague_already_put_is_not_repeated(self) -> None:
        self.wire.holding("tada", "U0COLLEAGUE")

        assert slack_reactions.add_reaction("xoxp-user", CHANNEL, TS, "tada") is True
        assert self.wire.added == []

    def test_a_merged_mark_nobody_put_is_added(self) -> None:
        assert slack_reactions.add_reaction("xoxp-user", CHANNEL, TS, "tada") is True
        assert self.wire.added == [("tada", "U0ADMIN")]

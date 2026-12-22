"""Colleagues read every chat post but the owner's own conversation with the bot, so each one is screened."""

from collections.abc import Iterator
from dataclasses import dataclass, field

import pytest
from django.test import TestCase

from teatree.core.colleague_actions import REVIEW_REQUEST_POST
from teatree.core.models import ConfigSetting
from teatree.core.on_behalf_egress import OnBehalfSlackEgress
from teatree.core.send_proxy import WordingRefusedError
from teatree.types import RawAPIDict
from tests._declared_repos import declaring, entry
from tests.teatree_core._on_behalf_gate_helpers import seed_permitting_posture

_CHANNEL = "C_REVIEWS"
_OWN_CONVERSATION = "D_OWNER"
_TEXT = "Please review: the factory now reads every row"
_REPOSITORY_TARGETS = (
    "https://gitlab.com/acme/product/-/merge_requests/7",
    "https://github.com/souliane/teatree/pull/7",
    "acme/product",
    "https://forge.example.org/souliane/teatree/pull/7",
)


@dataclass
class _Chat:
    posted: list[str] = field(default_factory=list)

    def _is_self_dm(self, channel: str) -> bool:
        return channel == _OWN_CONVERSATION

    def route_token(self, channel: str) -> str:
        return "xoxp-user"

    def post_routed(self, *, channel: str, text: str, thread_ts: str = "", as_bot: bool = False) -> RawAPIDict:
        self.posted.append(text)
        return {"ok": True, "ts": "1.1"}

    def post_message(self, *, channel: str, text: str, thread_ts: str = "") -> RawAPIDict:
        self.posted.append(text)
        return {"ok": True, "ts": "1.2"}


@pytest.fixture(autouse=True)
def _declared_repositories() -> Iterator[None]:
    ConfigSetting.objects.set_value("send_proxy_allowlist", [f"slack:{_CHANNEL}"])
    with declaring(
        [
            entry("product", "acme/product", product_workflow=True),
            entry("teatree", "souliane/teatree", forge="github"),
        ]
    ):
        yield


class TestEveryColleagueChatPostIsScreened(TestCase):
    def _post(self, chat: _Chat, *, channel: str = _CHANNEL, about: str) -> None:
        seed_permitting_posture()
        OnBehalfSlackEgress(chat).post(
            channel=channel, text=_TEXT, target=about, action=REVIEW_REQUEST_POST, receipt=False
        )

    def test_a_review_request_naming_the_machinery_is_held_with_zero_posts_whatever_repository_it_is_about(
        self,
    ) -> None:
        for about in _REPOSITORY_TARGETS:
            with self.subTest(about=about):
                chat = _Chat()

                with pytest.raises(WordingRefusedError, match="names the machinery"):
                    self._post(chat, about=about)

                assert chat.posted == []

    def test_a_review_request_with_no_repository_target_in_a_colleague_channel_is_held(self) -> None:
        chat = _Chat()

        with pytest.raises(WordingRefusedError, match="names the machinery"):
            self._post(chat, about="1780757000.000100")

        assert chat.posted == []

    def test_a_post_to_the_owners_own_conversation_with_the_bot_is_not_screened(self) -> None:
        chat = _Chat()

        self._post(chat, channel=_OWN_CONVERSATION, about="https://gitlab.com/acme/product/-/merge_requests/7")

        assert chat.posted == [_TEXT]

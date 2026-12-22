"""OnBehalfSlackEgress.post: the bot-authored, byte-exact variant an approved text goes out as."""

from dataclasses import dataclass, field
from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.core.models import ConfigSetting, OnBehalfApproval
from teatree.core.on_behalf_egress import OnBehalfSlackEgress
from teatree.core.send_proxy import SendBlockedError
from teatree.types import RawAPIDict
from tests.teatree_core._on_behalf_gate_helpers import seed_forbidding_posture, seed_permitting_posture

_CHANNEL = "C_CREW"
_TARGET = "publication:7:abc"
_ACTION = "publication_post"
_TEXT = "line one of a long sentence that must stay on a single line however long it grows past ninety characters"


@dataclass
class _Backend:
    posted: list[dict[str, object]] = field(default_factory=list)

    def _is_self_dm(self, channel: str) -> bool:
        return False

    def route_token(self, channel: str) -> str:
        return "xoxp-user"

    def post_routed(self, *, channel: str, text: str, thread_ts: str = "", as_bot: bool = False) -> RawAPIDict:
        self.posted.append({"channel": channel, "text": text, "as_bot": as_bot})
        return {"ok": True, "ts": "1.1"}

    def get_permalink(self, *, channel: str, ts: str) -> str:
        return "https://slack.example/p1"


@pytest.fixture(autouse=True)
def _allow_the_crew_channel() -> None:
    ConfigSetting.objects.set_value("send_proxy_allowlist", [f"slack:{_CHANNEL}"])


class TestExactBotPost(TestCase):
    def test_as_bot_posts_under_the_bot_even_when_the_owner_voice_is_permitted(self) -> None:
        seed_permitting_posture()
        backend = _Backend()
        OnBehalfSlackEgress(backend).post(
            channel=_CHANNEL, text=_TEXT, target=_TARGET, action=_ACTION, as_bot=True, receipt=False
        )
        assert [post["as_bot"] for post in backend.posted] == [True]

    def test_the_default_post_keeps_the_owner_voice_when_it_is_permitted(self) -> None:
        seed_permitting_posture()
        backend = _Backend()
        OnBehalfSlackEgress(backend).post(channel=_CHANNEL, text=_TEXT, target=_TARGET, action=_ACTION, receipt=False)
        assert [post["as_bot"] for post in backend.posted] == [False]

    def test_exact_refuses_a_text_the_send_proxy_would_redact(self) -> None:
        seed_permitting_posture()
        backend = _Backend()
        with (
            patch("teatree.core.send_proxy._redact_terms", lambda _overlay: ["SECRETCORP"]),
            pytest.raises(SendBlockedError, match="would change the text"),
        ):
            OnBehalfSlackEgress(backend).post(
                channel=_CHANNEL,
                text="news about SECRETCORP",
                target=_TARGET,
                action=_ACTION,
                exact=True,
                receipt=False,
            )
        assert backend.posted == []

    def test_without_exact_a_redacted_text_still_posts_redacted(self) -> None:
        seed_permitting_posture()
        backend = _Backend()
        with patch("teatree.core.send_proxy._redact_terms", lambda _overlay: ["SECRETCORP"]):
            OnBehalfSlackEgress(backend).post(
                channel=_CHANNEL, text="news about SECRETCORP", target=_TARGET, action=_ACTION, receipt=False
            )
        assert "SECRETCORP" not in str(backend.posted[0]["text"])

    def test_exact_posts_a_clean_text_byte_for_byte(self) -> None:
        seed_forbidding_posture()
        backend = _Backend()
        OnBehalfApproval.record(target=_TARGET, action=_ACTION, approver_id="U-OWNER")
        OnBehalfSlackEgress(backend).post(
            channel=_CHANNEL, text=_TEXT, target=_TARGET, action=_ACTION, as_bot=True, exact=True, receipt=False
        )
        assert [post["text"] for post in backend.posted] == [_TEXT]

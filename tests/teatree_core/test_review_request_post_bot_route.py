"""The review request goes out under the bot whenever a post in the owner's name is held."""

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, cast

import django.test

from teatree.core.models import Mode, ModeOverride
from teatree.core.on_behalf_egress import bot_route, gated_channel_wire_call
from teatree.loop.domain_ship_jobs import _review_request_sender_runs
from teatree.types import RawAPIDict

if TYPE_CHECKING:
    from teatree.core.backend_factory import OverlayBackends


@dataclass
class _Messaging:
    routed: list[tuple[str, str, bool]] = field(default_factory=list)
    plain: list[tuple[str, str]] = field(default_factory=list)

    def post_routed(self, *, channel: str, text: str, thread_ts: str = "", as_bot: bool = False) -> RawAPIDict:
        self.routed.append((channel, text, as_bot))
        return {"ok": True, "ts": "1.1"}

    def post_message(self, *, channel: str, text: str, thread_ts: str = "") -> RawAPIDict:
        self.plain.append((channel, text))
        return {"ok": True, "ts": "1.2"}


def _pin(name: str, allowed: list[str]) -> None:
    Mode.objects.update_or_create(name=name, defaults={"entries": {}, "allowed_actions": allowed})
    ModeOverride.objects.set_override(name, reason="pinned by the test")


@django.test.override_settings(USE_TZ=True, TIME_ZONE="UTC")
class TestTheReviewRequestIdentity(django.test.TestCase):
    def test_under_afk_it_posts_through_the_bot_route(self) -> None:
        _pin("afk", ["review_request_post"])
        messaging = _Messaging()

        gated_channel_wire_call(messaging, channel="C_REVIEW", text="please review", route=bot_route())

        assert messaging.routed == [("C_REVIEW", "please review", True)]
        assert messaging.plain == []

    def test_under_present_it_keeps_the_channel_policy(self) -> None:
        _pin("present", ["*"])
        messaging = _Messaging()

        gated_channel_wire_call(messaging, channel="C_REVIEW", text="please review", route=bot_route())

        assert messaging.plain == [("C_REVIEW", "please review")]
        assert messaging.routed == []


@django.test.override_settings(USE_TZ=True, TIME_ZONE="UTC")
class TestTheShipLoopKnowsWhetherTheSenderRuns(django.test.TestCase):
    def _backend(self) -> "OverlayBackends":
        @dataclass
        class _Backend:
            messaging: object = field(default_factory=_Messaging)

        return cast("OverlayBackends", _Backend())

    def test_a_preset_that_holds_the_review_request_tells_ship_to_ask(self) -> None:
        _pin("afk", ["review_request_resume_post"])

        assert _review_request_sender_runs(self._backend()) is False

    def test_a_preset_that_allows_it_lets_the_followup_sender_post(self) -> None:
        _pin("afk", ["review_request_post"])
        Mode.objects.filter(name="afk").update(entries={"followup": True})

        assert _review_request_sender_runs(self._backend()) is True

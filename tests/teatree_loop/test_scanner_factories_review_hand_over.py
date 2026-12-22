"""Review hand-overs are read in a channel only where the instance brings the reader and a chat; else the forge asks."""

from types import SimpleNamespace
from typing import TYPE_CHECKING, cast

import pytest

from teatree.backends.slack.bot import SlackBotBackend
from teatree.core.backend_factory import OverlayBackends
from teatree.deployment_mode import MODE_SETTING
from teatree.loop.scanner_factories import _review_channel_assignments_scanner_for
from teatree.loop.scanners.review_channel_assignments import ReviewChannelAssignmentScanner
from teatree.seam_default.credentials import FACTORY_OVERLAY

if TYPE_CHECKING:
    from teatree.core.overlay import OverlayBase


def _hand_over_scanner(*, reader: bool = True, chat: bool = True, person_token: bool = True) -> object:
    config = SimpleNamespace(get_review_broadcast_channels=lambda: [("review", "C0REVIEW")])
    overlay = SimpleNamespace(config=config, review_handover_link=(lambda _reply, _urls: "") if reader else None)
    user_token = "xoxp-test" if person_token else ""
    messaging = SlackBotBackend(bot_token="xoxb-test", user_token=user_token, user_id="U0PERSON") if chat else None
    backends = OverlayBackends(
        name=FACTORY_OVERLAY, messaging=messaging, overlay=cast("OverlayBase", overlay), identities=("person",)
    )
    return _review_channel_assignments_scanner_for(backends)


class TestTheReviewChannelHandOver:
    def test_it_is_read_only_on_a_personal_instance_bringing_its_reader_and_a_chat(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(MODE_SETTING, "personal")

        assert isinstance(_hand_over_scanner(), ReviewChannelAssignmentScanner)
        without = (
            _hand_over_scanner(reader=False),
            _hand_over_scanner(chat=False),
            _hand_over_scanner(person_token=False),
        )
        assert without == (None, None, None)

        monkeypatch.setenv(MODE_SETTING, "company")
        assert _hand_over_scanner() is None

import os
from unittest.mock import create_autospec, patch

import pytest
from django.test import TestCase

from teatree.core.backend_protocols import MessagingBackend
from teatree.core.models import ScannedBroadcast
from teatree.core.overlay_loader import get_overlay
from teatree.loop.scanners.slack_broadcast_mr_classifier import ForgeMrStateClassifier
from teatree.loop.scanners.slack_broadcasts import SlackBroadcastsScanner
from teatree.ops.models import UnreadableBroadcastLink
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.types import RawAPIDict, ScannerError
from tests._broadcast_scan_kit import CHANNEL, TS, GitlabForge, answer, api_url, mr_url, refusal

pytestmark = pytest.mark.usefixtures("factory_scene")

_READABLE = mr_url("example-product", 12)
_GONE = mr_url("example-client", 7536)
_REFUSED = mr_url("mailer", 3)


def _scan(text: str, overlay: str = FACTORY_OVERLAY) -> None:
    backend = create_autospec(MessagingBackend, instance=True)
    backend.auth_test.return_value = {"ok": True, "user_id": "U_BOT"}

    def history(*, channel: str) -> list[RawAPIDict]:
        return [{"text": text, "ts": TS}] if channel == CHANNEL else []

    SlackBroadcastsScanner(
        backend=backend,
        channels=[CHANNEL],
        fetch_channel_history=history,
        classify_mrs=ForgeMrStateClassifier(),
        overlay=overlay,
    ).scan()


class _ReadsBroadcastLinks(TestCase):
    def setUp(self) -> None:
        self.forge = GitlabForge(
            {
                api_url("example-product", 12): answer(),
                api_url("example-client", 7536): refusal(404),
                api_url("mailer", 3): refusal(401),
            }
        )
        self.enterContext(patch.dict(os.environ, {"PATH": ""}))
        self.enterContext(patch("teatree.utils.forge_http.ForgeSession.get", staticmethod(self.forge)))
        self.enterContext(
            patch("teatree.core.overlays.forge_credential_provider.read_pass", return_value="not-a-real-credential")
        )


class TestALinkTheBotCannotReadIsSkippedAndCounted(_ReadsBroadcastLinks):
    def test_a_404_beside_a_readable_link_is_counted_and_the_readable_one_reviewed(self) -> None:
        _scan(f"please review {_GONE} and {_READABLE}")

        assert ScannedBroadcast.objects.get(channel=CHANNEL, slack_ts=TS).mr_urls == [_READABLE]
        assert [(link.url, link.http_status) for link in UnreadableBroadcastLink.objects.all()] == [(_GONE, 404)]

    def test_the_count_is_kept_for_every_overlays_scanner(self) -> None:
        _scan(f"please review {_GONE} and {_READABLE}", overlay="t3-teatree")

        assert UnreadableBroadcastLink.objects.filter(url=_GONE).exists()

    def test_without_the_hook_core_skips_a_404_but_keeps_no_count(self) -> None:
        with patch.object(get_overlay(FACTORY_OVERLAY), "broadcast_links", None):
            _scan(f"please review {_GONE} and {_READABLE}")

        assert ScannedBroadcast.objects.get(channel=CHANNEL, slack_ts=TS).mr_urls == [_GONE, _READABLE]
        assert UnreadableBroadcastLink.objects.count() == 0

    def test_without_the_hook_a_401_fails_the_scan_as_core_does(self) -> None:
        with patch.object(get_overlay(FACTORY_OVERLAY), "broadcast_links", None), pytest.raises(ScannerError):
            _scan(f"please review {_REFUSED} and {_READABLE}")

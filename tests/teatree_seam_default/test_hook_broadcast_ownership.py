import os
from unittest.mock import create_autospec, patch

import pytest
from django.core.exceptions import ImproperlyConfigured
from django.test import TestCase

from teatree.core.backend_protocols import MessagingBackend
from teatree.core.models import ScannedBroadcast
from teatree.core.overlay_loader import get_overlay
from teatree.loop.scanners.slack_broadcast_mr_classifier import ForgeMrStateClassifier
from teatree.loop.scanners.slack_broadcasts import SlackBroadcastsScanner
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.types import RawAPIDict, ScannerError, ScannerErrorClass
from tests._broadcast_scan_kit import CHANNEL, TS, GitlabForge, answer, api_url, mr_url

pytestmark = pytest.mark.usefixtures("factory_scene")

_OWNED = mr_url("example-product", 12)
_UNOWNED = mr_url("shared/example-library", 1)
_TEXT = f"please review {_UNOWNED} and {_OWNED}"


def _scan(overlay: str) -> None:
    backend = create_autospec(MessagingBackend, instance=True)
    backend.auth_test.return_value = {"ok": True, "user_id": "U_BOT"}

    def history(*, channel: str) -> list[RawAPIDict]:
        return [{"text": _TEXT, "ts": TS}] if channel == CHANNEL else []

    SlackBroadcastsScanner(
        backend=backend,
        channels=[CHANNEL],
        fetch_channel_history=history,
        classify_mrs=ForgeMrStateClassifier(),
        overlay=overlay,
    ).scan()


class _ScansABroadcastWithAnUnownedLink(TestCase):
    def setUp(self) -> None:
        self.forge = GitlabForge(
            {api_url("example-product", 12): answer(), api_url("shared/example-library", 1): answer()}
        )
        self.enterContext(patch.dict(os.environ, {"PATH": ""}))
        self.enterContext(patch("teatree.utils.forge_http.ForgeSession.get", staticmethod(self.forge)))
        self.enterContext(
            patch("teatree.core.overlays.forge_credential_provider.read_pass", return_value="not-a-real-credential")
        )

    def recorded_links(self) -> list[str]:
        return ScannedBroadcast.objects.get(channel=CHANNEL, slack_ts=TS).mr_urls


class TestALinkNoOverlayOwnsIsLeftOutOfTheBroadcast(_ScansABroadcastWithAnUnownedLink):
    def test_only_the_owned_link_is_read_and_recorded(self) -> None:
        _scan(FACTORY_OVERLAY)

        assert self.forge.seen == [api_url("example-product", 12)]
        assert self.recorded_links() == [_OWNED]

    def test_the_filter_applies_to_every_overlays_scanner(self) -> None:
        _scan("t3-teatree")

        assert self.forge.seen == [api_url("example-product", 12)]
        assert self.recorded_links() == [_OWNED]

    def test_without_the_hook_the_unowned_link_fails_the_scan_as_core_does(self) -> None:
        with patch.object(get_overlay(FACTORY_OVERLAY), "owned_urls", None), pytest.raises(ScannerError) as raised:
            _scan(FACTORY_OVERLAY)

        assert raised.value.error_class is ScannerErrorClass.AUTH
        assert ScannedBroadcast.objects.count() == 0


class TestAnUnreadableRegistryReadsNoLinkWithAToken(_ScansABroadcastWithAnUnownedLink):
    def test_the_message_is_not_handled_and_no_forge_is_asked(self) -> None:
        with patch("teatree.core.overlay_loader.get_all_overlays", side_effect=ImproperlyConfigured("broken")):
            _scan(FACTORY_OVERLAY)

        assert self.forge.seen == []
        assert ScannedBroadcast.objects.count() == 0

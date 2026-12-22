import os
from collections.abc import Callable
from unittest.mock import create_autospec, patch

import httpx
import pytest
from django.test import TestCase

from teatree import forge_credentials
from teatree.colleague_review import broadcast_ownership
from teatree.core.backend_protocols import MessagingBackend
from teatree.core.models import ScannedBroadcast
from teatree.loop.scanners import repository_scope
from teatree.loop.scanners.base import ScanSignal
from teatree.loop.scanners.slack_broadcast_mr_classifier import ForgeMrStateClassifier
from teatree.loop.scanners.slack_broadcasts import SlackBroadcastsScanner
from teatree.types import RawAPIDict, ScannerError, ScannerErrorClass
from tests._declared_repos import declaring, entry
from tests._outbound_wire import URL_NOT_ON_THE_FORGE

pytestmark = pytest.mark.usefixtures("factory_scene")

_OWNED = "https://gitlab.com/example-group/example-product/-/merge_requests/12"
_OWNED_API = "https://gitlab.com/api/v4/projects/example-group%2Fexample-product/merge_requests/12"
_UNOWNED_GITLAB = "https://gitlab.com/example-group/shared/example-library/-/merge_requests/1"
_UNOWNED_GITHUB = "https://github.com/acme/unknown/pull/3"
_GRANT_SKIP = (
    f"slack_broadcasts: skipping {_UNOWNED_GITLAB}, review is refused on example-group/shared/example-library"
    " (gitlab): add or update its repos.repositories row with the review action"
)
_FAKE_CREDENTIAL = "not-a-real-credential"
_CHANNEL = "C0REVIEW"
_TS = "1779990001.000001"


def _gitlab_answers(seen: list[str]) -> Callable[..., httpx.Response]:
    payload = {"state": "opened", "upvotes": 0, "author": {"username": "a-colleague"}, "sha": "abc123"}

    def get(url: str, **_: object) -> httpx.Response:
        if not url.endswith("/approvals"):
            seen.append(url)
        return httpx.Response(200, json=payload, request=httpx.Request("GET", url))

    return get


class _ScansBroadcasts(TestCase):
    def setUp(self) -> None:
        repository_scope.warn_skipped.cache_clear()
        self.seen: list[str] = []
        self.enterContext(patch.dict(os.environ, {"PATH": ""}))
        self.enterContext(patch("teatree.utils.forge_http.ForgeSession.get", staticmethod(_gitlab_answers(self.seen))))
        self.read_pass = self.enterContext(
            patch("teatree.core.overlays.forge_credential_provider.read_pass", return_value=_FAKE_CREDENTIAL)
        )

    def _scan(self, text: str) -> list[ScanSignal]:
        backend = create_autospec(MessagingBackend, instance=True)
        backend.auth_test.return_value = {"ok": True, "user_id": "U_BOT"}

        def history(*, channel: str) -> list[RawAPIDict]:
            return [{"text": text, "ts": _TS}] if channel == _CHANNEL else []

        scanner = SlackBroadcastsScanner(
            backend=backend,
            channels=[_CHANNEL],
            fetch_channel_history=history,
            classify_mrs=ForgeMrStateClassifier(),
            overlay="t3-teatree",
        )
        return scanner.scan()


class TestALinkNoOverlayOwnsDoesNotFailTheScan(_ScansBroadcasts):
    def test_an_unowned_link_is_skipped_and_the_owned_link_beside_it_is_reviewed(self) -> None:
        with self.assertLogs(repository_scope.logger, level="WARNING") as logged:
            self._scan(f"please review {_UNOWNED_GITLAB} and {_OWNED}")
            signals = self._scan(f"please review {_UNOWNED_GITLAB} and {_OWNED}")

        assert [signal.kind for signal in signals] == ["slack.review_intent"]
        assert signals[0].payload["mr_url"] == _OWNED
        assert ScannedBroadcast.objects.get(channel=_CHANNEL, slack_ts=_TS).mr_urls == [_OWNED]
        assert self.seen == [_OWNED_API, _OWNED_API]
        assert [record.getMessage() for record in logged.records] == [_GRANT_SKIP]

    def test_a_repository_listed_without_review_is_skipped_with_a_warning(self) -> None:
        listed = entry("example-library", "example-group/shared/example-library", actions=["read", "comment"])

        with declaring([listed]), self.assertLogs(repository_scope.logger, level="WARNING") as logged:
            assert broadcast_ownership.owned_urls([_UNOWNED_GITLAB]) == []

        assert [record.getMessage() for record in logged.records] == [_GRANT_SKIP]

    def test_a_message_whose_only_link_is_unowned_yields_no_signal_and_no_row(self) -> None:
        assert self._scan(f"FYI {_UNOWNED_GITHUB}") == []

        assert ScannedBroadcast.objects.count() == 0
        assert self.seen == []

    def test_an_owned_link_with_no_credential_provider_still_fails_the_scan_as_auth(self) -> None:
        with (
            patch.object(forge_credentials, "_provider", forge_credentials._unregistered_provider),
            pytest.raises(ScannerError) as raised,
        ):
            self._scan(f"please review {_OWNED}")

        assert raised.value.error_class is ScannerErrorClass.AUTH
        assert ScannedBroadcast.objects.count() == 0

    def test_an_owned_link_with_an_empty_secret_still_fails_the_scan_as_auth(self) -> None:
        self.read_pass.return_value = ""

        with pytest.raises(ScannerError) as raised:
            self._scan(f"please review {_UNOWNED_GITLAB} and {_OWNED}")

        assert raised.value.error_class is ScannerErrorClass.AUTH
        assert ScannedBroadcast.objects.count() == 0
        assert self.seen == []


_OWNED_GITHUB = "https://github.com/example-group/example-product/pull/3"


class TestALinkOnAnotherHostNeverGetsTheToken(_ScansBroadcasts):
    def test_a_link_not_on_the_forge_gets_no_request_and_the_forge_link_beside_it_is_reviewed(self) -> None:
        signals = self._scan(f"please review {URL_NOT_ON_THE_FORGE} and {_OWNED}")

        assert [signal.kind for signal in signals] == ["slack.review_intent"]
        assert signals[0].payload["mr_url"] == _OWNED
        assert ScannedBroadcast.objects.get(channel=_CHANNEL, slack_ts=_TS).mr_urls == [_OWNED]
        assert self.seen == [_OWNED_API]

    def test_the_skip_names_the_link_and_the_reason_and_is_logged_once(self) -> None:
        with self.assertLogs(repository_scope.logger, level="WARNING") as logged:
            self._scan(f"please review {URL_NOT_ON_THE_FORGE} and {_OWNED}")
            self._scan(f"please review {URL_NOT_ON_THE_FORGE} and {_OWNED}")

        assert [record.getMessage() for record in logged.records] == [
            (
                f"slack_broadcasts: skipping {URL_NOT_ON_THE_FORGE}, not on the configured forge:"
                " host 'gitlab.com.other-host.example' is not 'gitlab.com'"
            )
        ]

    def test_the_skip_log_does_not_remember_every_link_anyone_posts(self) -> None:
        bound = repository_scope._SKIPPED_LINKS_REMEMBERED
        links = [
            f"https://gitlab.com.other-host.example/example-group/app/-/merge_requests/{n}" for n in range(bound + 1)
        ]

        assert broadcast_ownership.owned_urls(links) == []

        assert repository_scope.warn_skipped.cache_info().currsize == bound

    def test_an_owned_github_link_is_not_judged_by_the_gitlab_forge_host(self) -> None:
        with declaring([entry("example-product-on-github", "example-group/example-product", forge="github")]):
            assert broadcast_ownership.owned_urls([_OWNED_GITHUB]) == [_OWNED_GITHUB]

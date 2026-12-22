import os
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.db import DatabaseError
from django.test import TestCase
from django.utils import timezone

from teatree.core.models import ScannedBroadcast
from teatree.ops.models import UnreadableBroadcastLink
from teatree.seam_default.overlay import DefaultOverlay
from teatree.types import ScannerError, ScannerErrorClass
from tests._broadcast_scan_kit import CHANNEL, TS, GitlabForge, answer, api_url, mr_url, refusal, scan_message

pytestmark = pytest.mark.usefixtures("factory_scene")

_READABLE = mr_url("example-product", 12)
_UNREADABLE = mr_url("example-client", 36)
_OTHER_UNREADABLE = mr_url("example-client", 37)
_THIRD_UNREADABLE = mr_url("mailer", 3)
_FINGERPRINT = "factory-broadcast-unreadable-links"
_SCOPE_BODY = {"error": "insufficient_scope", "error_description": "Request was forbidden due to insufficient scope"}
_SHARED_TOKEN = "not-a-real-credential"


def _unreadable_signals() -> list[str]:
    return [s.summary for s in DefaultOverlay().get_health_signals() if s.fingerprint == _FINGERPRINT]


class TestAnUnreadableLinkIsSkippedPerLink(TestCase):
    def setUp(self) -> None:
        self.enterContext(patch.dict(os.environ, {"PATH": ""}))
        self.enterContext(
            patch("teatree.core.overlays.forge_credential_provider.read_pass", return_value=_SHARED_TOKEN)
        )

    def test_the_readable_link_is_reviewed_and_the_404_link_beside_it_is_counted(self) -> None:
        forge = GitlabForge({api_url("example-product", 12): answer(), api_url("example-client", 36): refusal(404)})
        self.enterContext(patch("teatree.utils.forge_http.ForgeSession.get", staticmethod(forge)))

        signals = scan_message(f"please review {_UNREADABLE} and {_READABLE}")

        assert [signal.kind for signal in signals] == ["slack.review_intent"]
        assert signals[0].payload["mr_url"] == _READABLE
        assert ScannedBroadcast.objects.get(channel=CHANNEL, slack_ts=TS).mr_urls == [_READABLE]
        link = UnreadableBroadcastLink.objects.get()
        assert (link.url, link.repository, link.http_status) == (
            _UNREADABLE,
            "example-group/example-client",
            404,
        )

    def test_a_message_whose_only_link_answers_404_or_a_plain_403_yields_nothing_and_is_not_re_read(self) -> None:
        for case in (refusal(404), refusal(403)):
            with self.subTest(status=case[0]):
                UnreadableBroadcastLink.objects.all().delete()
                forge = GitlabForge({api_url("example-client", 36): case})
                with patch("teatree.utils.forge_http.ForgeSession.get", staticmethod(forge)):
                    first = scan_message(f"review {_UNREADABLE}")
                    second = scan_message(f"review {_UNREADABLE}")

                assert (first, second) == ([], [])
                assert ScannedBroadcast.objects.count() == 0
                assert forge.seen == [api_url("example-client", 36)]
                assert UnreadableBroadcastLink.objects.get().http_status == case[0]

    def test_a_token_wide_failure_still_fails_the_scan_and_remembers_nothing(self) -> None:
        scope_header = {"WWW-Authenticate": 'Bearer error="insufficient_scope"'}
        cases = {
            "401": (refusal(401), ScannerErrorClass.AUTH),
            "429": (refusal(429), ScannerErrorClass.RATE_LIMIT),
            "403 scope header": (refusal(403, scope_header), ScannerErrorClass.AUTH),
            "403 scope body": ((403, _SCOPE_BODY, {}), ScannerErrorClass.AUTH),
        }
        for name, (case, error_class) in cases.items():
            with self.subTest(name):
                forge = GitlabForge({api_url("example-client", 36): case})
                with (
                    patch("teatree.utils.forge_http.ForgeSession.get", staticmethod(forge)),
                    pytest.raises(ScannerError) as raised,
                ):
                    scan_message(f"review {_UNREADABLE}")

                assert raised.value.error_class is error_class
                assert UnreadableBroadcastLink.objects.count() == 0
                assert ScannedBroadcast.objects.count() == 0

    def test_a_refusal_of_the_shared_token_fails_the_scan(self) -> None:
        forge = GitlabForge({api_url("example-product", 12): refusal(401)})
        with (
            patch("teatree.utils.forge_http.ForgeSession.get", staticmethod(forge)),
            pytest.raises(ScannerError) as raised,
        ):
            scan_message(f"review {_READABLE}")

        assert raised.value.error_class is ScannerErrorClass.AUTH
        assert forge.tokens == [_SHARED_TOKEN]
        assert UnreadableBroadcastLink.objects.count() == 0

    def test_a_link_read_a_day_ago_is_read_again_and_a_readable_one_is_forgotten_and_reviewed(self) -> None:
        refused = GitlabForge({api_url("example-client", 36): refusal(404)})
        with patch("teatree.utils.forge_http.ForgeSession.get", staticmethod(refused)):
            assert scan_message(f"review {_UNREADABLE}") == []
        UnreadableBroadcastLink.objects.update(checked_at=timezone.now() - timedelta(days=1, minutes=1))

        granted = GitlabForge({api_url("example-client", 36): answer()})
        with patch("teatree.utils.forge_http.ForgeSession.get", staticmethod(granted)):
            signals = scan_message(f"review {_UNREADABLE}")

        assert [signal.payload["mr_url"] for signal in signals] == [_UNREADABLE]
        assert UnreadableBroadcastLink.objects.count() == 0

    def test_readable_links_that_are_all_merged_beside_an_unreadable_one_record_no_broadcast(self) -> None:
        forge = GitlabForge(
            {
                api_url("example-product", 12): answer("merged", upvotes=1),
                api_url("example-client", 36): refusal(404),
            }
        )
        self.enterContext(patch("teatree.utils.forge_http.ForgeSession.get", staticmethod(forge)))

        assert scan_message(f"review {_UNREADABLE} and {_READABLE}") == []

        assert forge.seen == [api_url("example-client", 36), api_url("example-product", 12)]
        assert UnreadableBroadcastLink.objects.count() == 1
        assert ScannedBroadcast.objects.count() == 0


class TestTheUnreadableLinksAreCountedByRepositoryOnTheHealthChip(TestCase):
    def _remember(self, url: str, repository: str, *, age: timedelta = timedelta()) -> None:
        UnreadableBroadcastLink.objects.remember(url, repository, 404)
        UnreadableBroadcastLink.objects.filter(url=url).update(checked_at=timezone.now() - age)

    def test_there_is_no_signal_when_every_link_is_readable(self) -> None:
        assert _unreadable_signals() == []

    def test_one_warning_names_the_link_count_and_each_repositorys_count(self) -> None:
        self._remember(_UNREADABLE, "example-group/example-client")
        self._remember(_OTHER_UNREADABLE, "example-group/example-client")
        self._remember(_THIRD_UNREADABLE, "example-group/mailer")

        [signal] = [s for s in DefaultOverlay().get_health_signals() if s.fingerprint == _FINGERPRINT]

        assert signal.severity == "warning"
        assert signal.summary == (
            "review-request links the bot cannot read: 3 — example-group/example-client (2), example-group/mailer (1)"
        )

    def test_a_link_not_checked_for_two_days_is_no_longer_counted(self) -> None:
        self._remember(_UNREADABLE, "example-group/example-client", age=timedelta(days=2, minutes=1))

        assert _unreadable_signals() == []

    def test_a_link_unchecked_for_two_days_is_pruned_when_another_is_remembered(self) -> None:
        self._remember(_UNREADABLE, "example-group/example-client", age=timedelta(days=3))

        UnreadableBroadcastLink.objects.remember(_THIRD_UNREADABLE, "example-group/mailer", 404)

        assert list(UnreadableBroadcastLink.objects.values_list("url", flat=True)) == [_THIRD_UNREADABLE]

    def test_a_database_read_error_is_a_warning_not_a_crash(self) -> None:
        with patch.object(UnreadableBroadcastLink.objects, "counted", side_effect=DatabaseError("no table")):
            [summary] = _unreadable_signals()

        assert "no table" in summary

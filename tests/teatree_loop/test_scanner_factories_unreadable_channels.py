"""A review-channel list that cannot be read fails its own scanner when it runs, never the loop that builds it."""

from collections.abc import Iterator
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast
from unittest.mock import patch

import pytest

from teatree.backends.slack.bot import SlackBotBackend
from teatree.config.repos_row import DeclaredReposUnreadableError
from teatree.core.backend_factory import OverlayBackends
from teatree.deployment_mode import MODE_SETTING
from teatree.loop.scanner_factories import _review_channel_assignments_scanner_for, _slack_broadcasts_scanner_for
from teatree.loops.inbox.loop import MINI_LOOP as INBOX_LOOP
from teatree.seam_default.config import DefaultOverlayConfig
from teatree.seam_default.credentials import FACTORY_OVERLAY

if TYPE_CHECKING:
    from teatree.core.overlay import OverlayBase

pytestmark = pytest.mark.django_db


def _unreadable_row() -> None:
    msg = "the repository row could not be read from the control database"
    raise DeclaredReposUnreadableError(msg)


@pytest.fixture(autouse=True)
def _personal_and_unreadable(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv(MODE_SETTING, "personal")
    with patch("teatree.seam_default.repos.readable_declared_row", side_effect=_unreadable_row):
        yield


def _backend() -> OverlayBackends:
    overlay = SimpleNamespace(config=DefaultOverlayConfig(), review_handover_link=lambda _reply, _urls: "")
    return OverlayBackends(
        name=FACTORY_OVERLAY,
        messaging=SlackBotBackend(bot_token="xoxb-test", user_token="xoxp-test", user_id="U0PERSON"),
        overlay=cast("OverlayBase", overlay),
        identities=("person",),
    )


class TestAnUnreadableChannelList:
    def test_the_inbox_loop_still_builds_its_other_jobs(self) -> None:
        names = [job.scanner.name for job in INBOX_LOOP.build_jobs(backends=[_backend()])]

        assert "slack_mentions" in names
        assert "review_channel_assignments" in names

    def test_the_hand_over_scanner_reports_the_failed_read_when_it_runs(self) -> None:
        scanner = _review_channel_assignments_scanner_for(_backend())

        assert scanner is not None
        with (
            patch("teatree.loop.scanners.review_channel_assignments.review_loop_enabled", return_value=True),
            pytest.raises(DeclaredReposUnreadableError),
        ):
            scanner.scan()

    def test_the_broadcast_scanner_reports_the_failed_read_when_it_runs(self) -> None:
        scanner = _slack_broadcasts_scanner_for(_backend())

        assert scanner is not None
        with pytest.raises(DeclaredReposUnreadableError):
            scanner.scan()

"""An admin's line the self-output guard drops leaves one health signal; the factory's own output leaves none."""

import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.test import TestCase

from teatree.backends.slack.receiver import ListenerCallbacks, QueuePaths, _run_single_overlay
from teatree.backends.slack.self_identity import OwnSlackIdentity
from teatree.core.factory.dropped_admin_line import record_dropped_admin_line
from teatree.core.models import ConfigSetting
from teatree.core.models.known_issue import KnownIssue

_OWN = OwnSlackIdentity(user_id="U0BOT", bot_id="B0BOT")
_ADMIN = "U0ADMIN"
_APP_POSTED_ADMIN_LINE = {
    "type": "message",
    "channel": "C0CHANNEL",
    "channel_type": "channel",
    "user": _ADMIN,
    "bot_id": "B0APP",
    "api_app_id": "A0APP",
    "ts": "1795534000.000100",
}


def _drive(tmp_path: Path, event: dict) -> None:
    import slack_sdk.socket_mode
    import slack_sdk.web
    from slack_sdk.socket_mode.request import SocketModeRequest

    mock_client = MagicMock()
    mock_client.socket_mode_request_listeners = []
    web_client = MagicMock()
    web_client.auth_test.return_value.data = {"ok": True, "user_id": _OWN.user_id, "bot_id": _OWN.bot_id}
    stop = threading.Event()

    def fake_connect() -> None:
        handler = mock_client.socket_mode_request_listeners[0]
        handler(mock_client, SocketModeRequest(type="events_api", envelope_id="e1", payload={"event": event}))
        stop.set()

    mock_client.connect = fake_connect
    with (
        patch.object(slack_sdk.socket_mode, "SocketModeClient", return_value=mock_client),
        patch.object(slack_sdk.web, "WebClient", return_value=web_client),
    ):
        _run_single_overlay(
            overlay=("ov", "xapp", "xoxb"),
            queues=QueuePaths(events=tmp_path / "events.jsonl", reactions=tmp_path / "reactions.jsonl"),
            stop_event=stop,
            callbacks=ListenerCallbacks(on_event=MagicMock(), on_dropped=record_dropped_admin_line),
        )


class TestAnAdminLineTheSelfOutputGuardDrops(TestCase):
    def setUp(self) -> None:
        ConfigSetting.objects.set_value("overlays", {"ov": {"slack_user_id": _ADMIN}})
        owner_backend = SimpleNamespace(user_id=_ADMIN)
        self.enterContext(
            patch("teatree.core.factory.dropped_admin_line.messaging_from_overlay", return_value=owner_backend)
        )

    def test_one_health_signal_names_the_message_and_the_guard(self) -> None:
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))

        _drive(tmp, _APP_POSTED_ADMIN_LINE)
        _drive(tmp, {**_APP_POSTED_ADMIN_LINE, "ts": "1795534000.000100"})

        [signal] = KnownIssue.objects.open()
        assert signal.kind == "slack_admin_line_dropped"
        assert "1795534000.000100" in signal.summary
        assert "self-output guard" in signal.summary
        assert signal.severity == KnownIssue.Severity.WARNING

    def test_the_factorys_own_output_and_a_stranger_leave_no_signal(self) -> None:
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        own = {"type": "message", "channel": "C0CHANNEL", "user": _OWN.user_id, "bot_id": _OWN.bot_id, "ts": "2.0"}
        stranger = {**_APP_POSTED_ADMIN_LINE, "user": "U0STRANGER", "ts": "3.0"}

        _drive(tmp, own)
        _drive(tmp, stranger)

        assert not KnownIssue.objects.exists()

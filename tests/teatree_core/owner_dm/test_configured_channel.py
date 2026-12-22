"""An owner message is never lost because the configured owner channel is not visible to the bot."""

from unittest.mock import MagicMock, patch

from django.test import TestCase

from teatree.core.modelkit.notify_policy import NotifyAudience
from teatree.core.models.known_issue import KnownIssue
from teatree.core.notify import NotifyKind, notify_user_outcome
from teatree.core.notify_types import NotifyOptions
from teatree.core.owner_dm.configured_channel import UNREACHABLE_KIND

_CONFIGURED = "D0ZX7CV5BNM"


def _backend() -> MagicMock:
    backend = MagicMock()
    backend.open_dm.return_value = _CONFIGURED

    def post_message(*, channel: str, text: str, thread_ts: str = "", **_rest: object) -> dict[str, object]:
        if channel == _CONFIGURED:
            return {"ok": False, "error": "channel_not_found"}
        return {"ok": True, "ts": "1800000000.000001", "channel": channel}

    backend.post_message.side_effect = post_message
    backend.get_permalink.return_value = "https://acme.slack.com/archives/D0WE4RT8YUI/p1800000000000001"
    return backend


class TestAnInvisibleConfiguredOwnerChannelDoesNotSwallowTheMessage(TestCase):
    def setUp(self) -> None:
        self.backend = _backend()
        self.enterContext(patch("teatree.core.notify.resolve_user_id", return_value="U0OWNER"))
        self.enterContext(patch("teatree.core.notify.resolve_owner_dm_backend", return_value=(self.backend, None)))
        self.enterContext(patch("teatree.core.send_proxy._safe_allowlist_check", return_value=True))

    def test_the_message_reaches_the_direct_message_and_the_factory_raises_a_signal(self) -> None:
        outcome = notify_user_outcome(
            "Your merge request is waiting for review.",
            kind=NotifyKind.INFO,
            idempotency_key="invisible-channel-1",
            audience=NotifyAudience.ADMIN_ESCALATION,
            options=NotifyOptions(requested_push=True),
        )

        assert outcome.sent
        channels = [call.kwargs["channel"] for call in self.backend.post_message.call_args_list]
        assert channels == [_CONFIGURED, "U0OWNER"]
        [signal] = KnownIssue.objects.open().filter(kind=UNREACHABLE_KIND)
        assert _CONFIGURED in signal.summary

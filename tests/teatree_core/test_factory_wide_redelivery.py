"""A notice for every admin that failed once is re-sent where it was meant to go, never into one admin's chat."""

from collections.abc import Iterator
from unittest.mock import MagicMock, patch

import pytest
from django.test import TestCase

from teatree.core.modelkit.notify_policy import NotifyAudience
from teatree.core.models import BotPing
from teatree.core.notify import NotifyKind, NotifyOptions, drain_undelivered_notifies, notify_user_outcome
from teatree.core.notify_types import NotifyReason
from tests._owner_channel import ADMIN_CHANNEL, admin_channel_set


@pytest.fixture(autouse=True)
def _admin_card_channel_set() -> Iterator[None]:
    """These tests choose the admin card channel themselves, including leaving it unset."""
    yield


_KEY = "shipping-hold:7"


def _backend(*, ok: bool) -> MagicMock:
    backend = MagicMock()
    backend.user_id = "U0ADMIN"
    backend.open_dm.side_effect = lambda user: f"D-{user}"
    backend.post_message.return_value = {"ok": ok, "ts": "1800000000.000100"} if ok else {"ok": False, "error": "x"}
    backend.get_permalink.return_value = ""
    return backend


def _send_once(backend: MagicMock) -> None:
    notify_user_outcome(
        "Shipping is on hold for the widget.",
        kind=NotifyKind.INFO,
        idempotency_key=_KEY,
        audience=NotifyAudience.ADMIN_ESCALATION,
        options=NotifyOptions(backend=backend, user_id="U0ADMIN", factory_wide=True, linkify=False),
    )


def _posted_to(backend: MagicMock) -> list[str]:
    return [call.kwargs["channel"] for call in backend.post_message.call_args_list]


class TestAFactoryWideNoticeIsResentToTheChannel(TestCase):
    def test_a_failed_notice_is_resent_in_the_admin_channel(self) -> None:
        with admin_channel_set():
            _send_once(_backend(ok=False))
            assert BotPing.objects.get(idempotency_key=_KEY).factory_wide

            backend = _backend(ok=True)
            delivered, _total = drain_undelivered_notifies(user_id="U0ADMIN", backend=backend)

        assert delivered == 1
        assert _posted_to(backend) == [ADMIN_CHANNEL]
        backend.open_dm.assert_not_called()

    def test_with_no_channel_set_the_notice_waits_and_opens_no_private_chat(self) -> None:
        backend = _backend(ok=True)

        outcome = notify_user_outcome(
            "Shipping is on hold for the widget.",
            kind=NotifyKind.INFO,
            idempotency_key=_KEY,
            audience=NotifyAudience.ADMIN_ESCALATION,
            options=NotifyOptions(backend=backend, user_id="U0ADMIN", factory_wide=True, linkify=False),
        )
        delivered, _total = drain_undelivered_notifies(user_id="U0ADMIN", backend=backend)

        assert outcome.reason is NotifyReason.NO_ADMIN_CHANNEL
        assert delivered == 0
        backend.post_message.assert_not_called()
        backend.open_dm.assert_not_called()
        assert BotPing.objects.get(idempotency_key=_KEY).factory_wide

    def test_a_notice_for_one_admin_is_resent_as_before(self) -> None:
        with patch("teatree.core.notify_targets.admin_card_channel", return_value=ADMIN_CHANNEL):
            notify_user_outcome(
                "Your own note.",
                kind=NotifyKind.INFO,
                idempotency_key="own-note:1",
                audience=NotifyAudience.ADMIN_ESCALATION,
                options=NotifyOptions(backend=_backend(ok=False), user_id="U0ADMIN", linkify=False),
            )

        assert not BotPing.objects.get(idempotency_key="own-note:1").factory_wide

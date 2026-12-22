"""Tests for the verified-delivery notify wrapper.

Keys carry a registered outage prefix so the push/pull classifier lets them reach
the transport under test — an outage page is also the case this verified fallback exists
for. The wrapper's own stand-down on a withheld signal is covered by
``tests/teatree_core/test_notify_pull_routing.py``.

``notify_with_fallback`` tries the canonical :func:`teatree.core.notify.notify_user`
path first and, when that path does not deliver (the silent-rc=1
class), automatically falls back to a direct messaging-backend send, then
**round-trip verifies** delivery via ``fetch_message`` and records which
transport actually delivered on the :class:`BotPing` row.

Only the unstoppable Slack HTTP boundary (``messaging_from_overlay`` /
the backend's ``post_message`` / ``fetch_message``) is mocked — the rest
of the notify + audit path runs for real against the DB.
"""

from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
from django.utils import timezone

from teatree.core.modelkit.notify_policy import NotifyAudience
from teatree.core.models import BotPing
from teatree.core.notify import notify_user_outcome
from teatree.core.notify_types import DELIVERED, NotifyOptions, NotifyOutcome, NotifyReason, RefusedTextError, blocked
from teatree.messaging.notify_with_fallback import NotifyTransport, notify_with_fallback
from tests._owner_channel import ADMIN_CHANNEL, admin_channel_set, slack_on_a_wire

# ast-grep-ignore: ac-django-no-pytest-django-db
pytestmark = pytest.mark.django_db

_FALLBACK_TARGET = "teatree.messaging.notify_with_fallback.messaging_from_overlay"
_PRIMARY_TARGET = "teatree.messaging.notify_with_fallback.notify_user_outcome"
_PRIMARY_FAILED = blocked(NotifyReason.DELIVERY_FAILED)


def _delivering_backend() -> MagicMock:
    """A backend whose direct send + round-trip read both succeed."""
    b = MagicMock()
    b.open_dm.return_value = "D-USER"
    b.post_message.return_value = {"ok": True, "ts": "1700000000.000100"}
    b.get_permalink.return_value = "https://acme.slack.com/archives/D-USER/p1700000000000100"
    b.fetch_message.return_value = {"ts": "1700000000.000100", "text": "the body"}
    return b


class TestPrimaryDelivers:
    def test_primary_success_skips_fallback_and_records_primary_transport(self) -> None:
        backend = _delivering_backend()
        with (
            patch(_PRIMARY_TARGET, return_value=DELIVERED) as primary,
            patch(_FALLBACK_TARGET, return_value=backend) as fallback_backend,
        ):
            result = notify_with_fallback(
                "the body",
                kind="info",
                idempotency_key="watchdog:doctor-unreachable:k-primary-ok",
                audience=NotifyAudience.ADMIN_DELIVERY,
                user_id="U_ME",
            )

        assert result.delivered is True
        assert result.transport == NotifyTransport.PRIMARY
        primary.assert_called_once()
        # The fallback transport must never be touched when the primary delivers.
        fallback_backend.assert_not_called()


class TestFallbackFires:
    def test_primary_failure_triggers_verified_fallback(self) -> None:
        backend = _delivering_backend()
        with (
            patch(_PRIMARY_TARGET, return_value=_PRIMARY_FAILED),
            patch(_FALLBACK_TARGET, return_value=backend),
        ):
            result = notify_with_fallback(
                "the body",
                kind="info",
                idempotency_key="watchdog:doctor-unreachable:k-fallback",
                audience=NotifyAudience.ADMIN_DELIVERY,
                user_id="U_ME",
            )

        assert result.delivered is True
        assert result.transport == NotifyTransport.FALLBACK
        # Fallback actually posted via the direct backend...
        backend.post_message.assert_called_once()
        posted_text = backend.post_message.call_args.kwargs["text"]
        assert "the body" in posted_text
        # ...and round-trip verified the landed message.
        backend.fetch_message.assert_called_once_with(channel="D-USER", ts="1700000000.000100")

        row = BotPing.objects.get(idempotency_key="watchdog:doctor-unreachable:k-fallback")
        assert row.status == BotPing.Status.SENT
        assert row.transport == NotifyTransport.FALLBACK.value
        assert row.posted_ts == "1700000000.000100"

    def test_fallback_records_primary_failure_for_observability(self) -> None:
        backend = _delivering_backend()
        with (
            patch(_PRIMARY_TARGET, return_value=_PRIMARY_FAILED),
            patch(_FALLBACK_TARGET, return_value=backend),
        ):
            notify_with_fallback(
                "the body",
                kind="info",
                idempotency_key="watchdog:doctor-unreachable:k-observe",
                audience=NotifyAudience.ADMIN_DELIVERY,
                user_id="U_ME",
            )

        row = BotPing.objects.get(idempotency_key="watchdog:doctor-unreachable:k-observe")
        # The original primary failure is surfaced so it stays diagnosable.
        assert "primary" in row.error_message.lower()


class TestFallbackVerificationGuards:
    def test_a_refused_primary_attempt_stays_refused_after_a_corrected_attempt(self) -> None:
        key = "watchdog:doctor-unreachable:corrected-during-delivery"
        original, corrected = _delivering_backend(), _delivering_backend()
        original.post_message.side_effect = RefusedTextError("The original message needs another line.")
        corrected.post_message.return_value = {"ok": False, "error": "server_error"}
        fallback = _delivering_backend()
        replacement = "The corrected plan is ready."

        def send_primary(text: str, backend: MagicMock) -> NotifyOutcome:
            with patch("teatree.core.notify.messaging_from_overlay", return_value=backend):
                return notify_user_outcome(
                    text,
                    kind="info",
                    idempotency_key=key,
                    audience=NotifyAudience.ADMIN_DELIVERY,
                    options=NotifyOptions(user_id="U_ME"),
                )

        def complete_both_primary_attempts(text: str, **_kwargs: object) -> NotifyOutcome:
            outcome = send_primary(text, original)
            assert not send_primary(replacement, corrected).sent
            return outcome

        with (
            patch(_PRIMARY_TARGET, side_effect=complete_both_primary_attempts),
            patch(_FALLBACK_TARGET, return_value=fallback),
        ):
            result = notify_with_fallback(
                "The original plan.",
                kind="info",
                idempotency_key=key,
                audience=NotifyAudience.ADMIN_DELIVERY,
                user_id="U_ME",
            )

        assert not result.delivered
        fallback.post_message.assert_not_called()
        row = BotPing.objects.get(idempotency_key=key)
        assert row.text == replacement
        assert row.status == BotPing.Status.FAILED

    def test_a_fallback_contract_refusal_is_held_under_the_same_key(self) -> None:
        key = "watchdog:doctor-unreachable:invalid-fallback"
        backend, wire = slack_on_a_wire()

        with (
            admin_channel_set(),
            patch.object(backend, "open_dm", return_value=ADMIN_CHANNEL) as open_dm,
            patch(_PRIMARY_TARGET, return_value=_PRIMARY_FAILED),
            patch(_FALLBACK_TARGET, return_value=backend),
        ):
            for _ in range(2):
                result = notify_with_fallback(
                    "The rollout plan, cut short...",
                    kind="info",
                    idempotency_key=key,
                    audience=NotifyAudience.ADMIN_DELIVERY,
                    user_id="U_ME",
                )
                assert result.delivered is False

        assert not wire.posts
        open_dm.assert_called_once()
        assert BotPing.objects.get(idempotency_key=key).status == BotPing.Status.REFUSED

    @pytest.mark.parametrize(
        ("previous_text", "age"),
        [
            ("The earlier wording.", timedelta(0)),
            ("the body", BotPing.REFUSED_HOLD + timedelta(seconds=1)),
        ],
        ids=["corrected", "expired"],
    )
    def test_a_recoverable_refusal_can_deliver_through_fallback(self, previous_text: str, age: timedelta) -> None:
        key = "watchdog:doctor-unreachable:retry-fallback"
        BotPing.objects.create(
            idempotency_key=key,
            kind=BotPing.Kind.INFO,
            status=BotPing.Status.REFUSED,
            text=previous_text,
            posted_at=timezone.now() - age,
        )
        backend = _delivering_backend()
        with patch(_PRIMARY_TARGET, return_value=_PRIMARY_FAILED), patch(_FALLBACK_TARGET, return_value=backend):
            result = notify_with_fallback(
                "the body", kind="info", idempotency_key=key, audience=NotifyAudience.ADMIN_DELIVERY, user_id="U_ME"
            )

        assert result.delivered
        assert result.transport == NotifyTransport.FALLBACK
        assert BotPing.objects.get(idempotency_key=key).status == BotPing.Status.SENT

    def test_unverified_fallback_is_a_hard_failure(self) -> None:
        """A direct send whose round-trip read finds nothing is NOT delivered."""
        backend = _delivering_backend()
        backend.fetch_message.return_value = {}  # message never landed
        with (
            patch(_PRIMARY_TARGET, return_value=_PRIMARY_FAILED),
            patch(_FALLBACK_TARGET, return_value=backend),
        ):
            result = notify_with_fallback(
                "the body",
                kind="info",
                idempotency_key="watchdog:doctor-unreachable:k-unverified",
                audience=NotifyAudience.ADMIN_DELIVERY,
                user_id="U_ME",
            )

        assert result.delivered is False
        assert result.transport == NotifyTransport.NONE
        row = BotPing.objects.get(idempotency_key="watchdog:doctor-unreachable:k-unverified")
        # SENT_UNVERIFIED (not FAILED): the send returned a ts, so the DM almost
        # certainly landed — a NON-recoverable state that must never re-post.
        assert row.status == BotPing.Status.SENT_UNVERIFIED

    def test_fallback_post_failure_is_a_hard_failure(self) -> None:
        backend = _delivering_backend()
        backend.post_message.return_value = {"ok": False, "error": "channel_not_found"}
        with (
            patch(_PRIMARY_TARGET, return_value=_PRIMARY_FAILED),
            patch(_FALLBACK_TARGET, return_value=backend),
        ):
            result = notify_with_fallback(
                "the body",
                kind="info",
                idempotency_key="watchdog:doctor-unreachable:k-postfail",
                audience=NotifyAudience.ADMIN_DELIVERY,
                user_id="U_ME",
            )

        assert result.delivered is False
        assert result.transport == NotifyTransport.NONE
        # A failed direct send must never be round-trip "verified".
        backend.fetch_message.assert_not_called()

    def test_no_backend_for_fallback_is_a_hard_failure(self) -> None:
        with (
            patch(_PRIMARY_TARGET, return_value=_PRIMARY_FAILED),
            patch(_FALLBACK_TARGET, return_value=None),
        ):
            result = notify_with_fallback(
                "the body",
                kind="info",
                idempotency_key="watchdog:doctor-unreachable:k-nobackend",
                audience=NotifyAudience.ADMIN_DELIVERY,
                user_id="U_ME",
            )

        assert result.delivered is False
        assert result.transport == NotifyTransport.NONE


class TestFallbackClaimGuardsDoublePost:
    def test_fresh_sending_claim_blocks_a_second_fallback_post(self) -> None:
        """A concurrent fallback holding a fresh SENDING claim blocks a duplicate post."""
        backend = _delivering_backend()
        BotPing.objects.create(
            idempotency_key="watchdog:doctor-unreachable:k-race",
            kind=BotPing.Kind.INFO,
            status=BotPing.Status.SENDING,
            text="the body",
        )
        with (
            patch(_PRIMARY_TARGET, return_value=_PRIMARY_FAILED),
            patch(_FALLBACK_TARGET, return_value=backend),
            # Force reaching the claim CAS so it — not the recoverable gate — is
            # the guard under test.
            patch("teatree.messaging.notify_with_fallback._primary_failure_is_recoverable", return_value=True),
        ):
            result = notify_with_fallback(
                "the body",
                kind="info",
                idempotency_key="watchdog:doctor-unreachable:k-race",
                audience=NotifyAudience.ADMIN_DELIVERY,
                user_id="U_ME",
            )

        assert result.delivered is False
        assert result.transport == NotifyTransport.NONE
        # The claim CAS stood the second caller down — no duplicate DM.
        backend.post_message.assert_not_called()

    def test_sent_unverified_row_is_never_reposted(self) -> None:
        """A SENT_UNVERIFIED row is terminal — a retry never re-posts the sent DM."""
        backend = _delivering_backend()
        BotPing.objects.create(
            idempotency_key="watchdog:doctor-unreachable:k-uv-retry",
            kind=BotPing.Kind.INFO,
            status=BotPing.Status.SENT_UNVERIFIED,
            text="the body",
        )
        with (
            patch(_PRIMARY_TARGET, return_value=_PRIMARY_FAILED),
            patch(_FALLBACK_TARGET, return_value=backend),
        ):
            result = notify_with_fallback(
                "the body",
                kind="info",
                idempotency_key="watchdog:doctor-unreachable:k-uv-retry",
                audience=NotifyAudience.ADMIN_DELIVERY,
                user_id="U_ME",
            )

        assert result.delivered is False
        backend.post_message.assert_not_called()


class TestNoopDoesNotFallBack:
    def test_primary_noop_skips_fallback(self) -> None:
        """A NOOP (nothing configured) is not a transport failure — no fallback.

        The real ``notify_user`` records a NOOP row and returns False when no
        backend / user_id is configured; a fallback over the same unconfigured
        transport cannot help, so the wrapper must not even reach for it.
        """
        backend = _delivering_backend()

        def _record_noop_and_fail(*_a: object, **kwargs: object) -> NotifyOutcome:
            BotPing.objects.create(
                idempotency_key=str(kwargs["idempotency_key"]),
                kind=BotPing.Kind.INFO,
                status=BotPing.Status.NOOP,
                text="the body",
            )
            return blocked(NotifyReason.NO_USER_ID)

        with (
            patch(_PRIMARY_TARGET, side_effect=_record_noop_and_fail),
            patch(_FALLBACK_TARGET, return_value=backend) as fallback_backend,
        ):
            result = notify_with_fallback(
                "the body",
                kind="info",
                idempotency_key="watchdog:doctor-unreachable:k-noop",
                audience=NotifyAudience.ADMIN_DELIVERY,
                user_id="U_ME",
            )

        assert result.delivered is False
        assert result.transport == NotifyTransport.NONE
        # The fallback transport must never be reached for a NOOP.
        fallback_backend.assert_not_called()

    def test_primary_failed_transport_does_fall_back(self) -> None:
        """A FAILED transport error DOES trigger the fallback."""
        backend = _delivering_backend()

        def _record_failed_and_fail(*_a: object, **kwargs: object) -> NotifyOutcome:
            BotPing.objects.create(
                idempotency_key=str(kwargs["idempotency_key"]),
                kind=BotPing.Kind.INFO,
                status=BotPing.Status.FAILED,
                text="the body",
                error_message="Slack post failed: server_error",
            )
            return _PRIMARY_FAILED

        with (
            patch(_PRIMARY_TARGET, side_effect=_record_failed_and_fail),
            patch(_FALLBACK_TARGET, return_value=backend),
        ):
            result = notify_with_fallback(
                "the body",
                kind="info",
                idempotency_key="watchdog:doctor-unreachable:k-failed-transport",
                audience=NotifyAudience.ADMIN_DELIVERY,
                user_id="U_ME",
            )

        assert result.delivered is True
        assert result.transport == NotifyTransport.FALLBACK
        backend.post_message.assert_called_once()

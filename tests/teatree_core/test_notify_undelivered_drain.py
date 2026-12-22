"""Re-delivery drain for INFO DMs stranded with no backend (sub-agent shell)."""

from datetime import timedelta
from unittest.mock import MagicMock, patch

from django.test import TestCase
from django.utils import timezone

from teatree.core import notify as notify_module
from teatree.core import notify_targets
from teatree.core.modelkit.notify_policy import NotifyAudience
from teatree.core.models import BotPing
from teatree.core.notify import NotifyKind, drain_undelivered_notifies, notify_user_outcome
from teatree.core.notify_types import NotifyOptions, NotifyOutcome, NotifyReason, RefusedTextError
from teatree.types import RawAPIDict
from tests._owner_channel import ADMIN_CHANNEL, a_chat_is_set_up, slack_on_a_wire

_CUT_SHORT = "The rollout plan, cut short..."


def _backend() -> MagicMock:
    b = MagicMock()
    b.open_dm.return_value = "D-USER"
    b.post_message.return_value = {"ok": True, "ts": "1700000000.000000"}
    b.get_permalink.return_value = "https://acme.slack.com/archives/D-USER/p1700000000000000"
    return b


class TestDeliveryClaimOwnership(TestCase):
    def test_an_expired_sender_cannot_refuse_the_current_claim(self) -> None:
        key = "watchdog:doctor-unreachable:resumed-delivery"
        backend = _backend()
        replacement = "The new rollout plan is ready."

        def refuse_after_reclaim(**_kwargs: object) -> None:
            BotPing.objects.filter(idempotency_key=key).update(posted_at=timezone.now() - BotPing.SENDING_STALE_AFTER)
            BotPing.claim_delivery(key, kind="info", text=replacement)
            raise RefusedTextError("The original message needs another line.")

        backend.post_message.side_effect = refuse_after_reclaim
        outcome = notify_user_outcome(
            "The original rollout plan.",
            kind=NotifyKind.INFO,
            idempotency_key=key,
            audience=NotifyAudience.ADMIN_DELIVERY,
            options=NotifyOptions(backend=backend, user_id="U_ME"),
        )

        assert outcome.reason is NotifyReason.REFUSED
        row = BotPing.objects.get(idempotency_key=key)
        assert row.text == replacement
        assert row.status == BotPing.Status.SENDING


class TestRecoverableInfo(TestCase):
    def test_noop_info_row_is_recoverable(self) -> None:
        BotPing.objects.create(
            idempotency_key="watchdog:doctor-unreachable:subagent-dm-1",
            kind=BotPing.Kind.INFO,
            audience=NotifyAudience.ADMIN_DELIVERY.value,
            status=BotPing.Status.NOOP,
            text="task done",
            error_message="no messaging backend or user_id configured",
        )
        rows = list(BotPing.recoverable_info())
        assert [r.idempotency_key for r in rows] == ["watchdog:doctor-unreachable:subagent-dm-1"]

    def test_sent_info_row_is_not_recoverable(self) -> None:
        BotPing.objects.create(
            idempotency_key="watchdog:doctor-unreachable:already-sent",
            kind=BotPing.Kind.INFO,
            audience=NotifyAudience.ADMIN_DELIVERY.value,
            status=BotPing.Status.SENT,
            text="watchdog:doctor-unreachable:delivered",
            posted_ts="1700000000.000100",
        )
        assert list(BotPing.recoverable_info()) == []

    def test_question_kind_is_not_recovered_here(self) -> None:
        BotPing.objects.create(
            idempotency_key="watchdog:doctor-unreachable:deferred-q",
            kind=BotPing.Kind.QUESTION,
            audience=NotifyAudience.ADMIN_DELIVERY.value,
            status=BotPing.Status.NOOP,
            text="a question",
        )
        assert list(BotPing.recoverable_info()) == []

    def test_fresh_sending_is_not_recoverable(self) -> None:
        BotPing.objects.create(
            idempotency_key="watchdog:doctor-unreachable:in-flight",
            kind=BotPing.Kind.INFO,
            audience=NotifyAudience.ADMIN_DELIVERY.value,
            status=BotPing.Status.SENDING,
            text="being sent right now",
        )
        assert list(BotPing.recoverable_info()) == []

    def test_stale_sending_is_recoverable(self) -> None:
        row = BotPing.objects.create(
            idempotency_key="watchdog:doctor-unreachable:crashed-claim",
            kind=BotPing.Kind.INFO,
            audience=NotifyAudience.ADMIN_DELIVERY.value,
            status=BotPing.Status.SENDING,
            text="claimed then crashed",
        )
        BotPing.objects.filter(pk=row.pk).update(
            posted_at=timezone.now() - BotPing.SENDING_STALE_AFTER - timedelta(seconds=1),
        )
        assert [r.idempotency_key for r in BotPing.recoverable_info()] == ["watchdog:doctor-unreachable:crashed-claim"]

    def test_row_older_than_age_cutoff_is_not_recoverable(self) -> None:
        row = BotPing.objects.create(
            idempotency_key="watchdog:doctor-unreachable:weeks-stale",
            kind=BotPing.Kind.INFO,
            audience=NotifyAudience.ADMIN_DELIVERY.value,
            status=BotPing.Status.NOOP,
            text="recorded weeks ago",
        )
        BotPing.objects.filter(pk=row.pk).update(
            posted_at=timezone.now() - BotPing.REDELIVERY_AGE_CUTOFF - timedelta(hours=1),
        )
        assert list(BotPing.recoverable_info()) == []

    def test_attempt_exhausted_row_is_not_recoverable(self) -> None:
        BotPing.objects.create(
            idempotency_key="watchdog:doctor-unreachable:exhausted",
            kind=BotPing.Kind.INFO,
            audience=NotifyAudience.ADMIN_DELIVERY.value,
            status=BotPing.Status.NOOP,
            text="never delivers",
            attempts=BotPing.MAX_REDELIVERY_ATTEMPTS,
        )
        assert list(BotPing.recoverable_info()) == []

    def test_expired_row_is_not_recoverable(self) -> None:
        BotPing.objects.create(
            idempotency_key="watchdog:doctor-unreachable:abandoned",
            kind=BotPing.Kind.INFO,
            audience=NotifyAudience.ADMIN_DELIVERY.value,
            status=BotPing.Status.EXPIRED,
            text="given up on",
        )
        assert list(BotPing.recoverable_info()) == []


class TestExpireStaleInfo(TestCase):
    def test_aged_row_is_expired_terminally(self) -> None:
        row = BotPing.objects.create(
            idempotency_key="watchdog:doctor-unreachable:aged",
            kind=BotPing.Kind.INFO,
            audience=NotifyAudience.ADMIN_DELIVERY.value,
            status=BotPing.Status.NOOP,
            text="old noise",
        )
        BotPing.objects.filter(pk=row.pk).update(
            posted_at=timezone.now() - BotPing.REDELIVERY_AGE_CUTOFF - timedelta(hours=1),
        )
        assert BotPing.expire_stale_info() == 1
        assert BotPing.objects.get(pk=row.pk).status == BotPing.Status.EXPIRED

    def test_attempt_exhausted_row_is_expired_terminally(self) -> None:
        row = BotPing.objects.create(
            idempotency_key="watchdog:doctor-unreachable:capped",
            kind=BotPing.Kind.INFO,
            audience=NotifyAudience.ADMIN_DELIVERY.value,
            status=BotPing.Status.NOOP,
            text="hit the cap",
            attempts=BotPing.MAX_REDELIVERY_ATTEMPTS,
        )
        assert BotPing.expire_stale_info() == 1
        assert BotPing.objects.get(pk=row.pk).status == BotPing.Status.EXPIRED

    def test_fresh_under_cap_row_is_left_recoverable(self) -> None:
        BotPing.objects.create(
            idempotency_key="watchdog:doctor-unreachable:fresh",
            kind=BotPing.Kind.INFO,
            audience=NotifyAudience.ADMIN_DELIVERY.value,
            status=BotPing.Status.NOOP,
            text="still worth retrying",
            attempts=1,
        )
        assert BotPing.expire_stale_info() == 0
        assert [r.idempotency_key for r in BotPing.recoverable_info()] == ["watchdog:doctor-unreachable:fresh"]

    def test_sent_row_is_never_expired(self) -> None:
        row = BotPing.objects.create(
            idempotency_key="watchdog:doctor-unreachable:delivered",
            kind=BotPing.Kind.INFO,
            audience=NotifyAudience.ADMIN_DELIVERY.value,
            status=BotPing.Status.SENT,
            text="already gone",
            posted_ts="1700000000.000100",
        )
        BotPing.objects.filter(pk=row.pk).update(
            posted_at=timezone.now() - BotPing.REDELIVERY_AGE_CUTOFF - timedelta(hours=1),
        )
        assert BotPing.expire_stale_info() == 0
        assert BotPing.objects.get(pk=row.pk).status == BotPing.Status.SENT


class TestDrainUndeliveredNotifies(TestCase):
    def test_redelivers_stranded_info_dm_when_backend_now_available(self) -> None:
        BotPing.objects.create(
            idempotency_key="watchdog:doctor-unreachable:subagent-dm-2",
            kind=BotPing.Kind.INFO,
            audience=NotifyAudience.ADMIN_DELIVERY.value,
            status=BotPing.Status.NOOP,
            text="sub-agent finished its on-behalf post",
            error_message="no messaging backend or user_id configured",
        )
        backend = _backend()
        with patch("teatree.core.notify.messaging_from_overlay", return_value=backend):
            delivered, total = drain_undelivered_notifies(user_id="U_ME")

        assert (delivered, total) == (1, 1)
        backend.post_message.assert_called_once()
        assert "sub-agent finished its on-behalf post" in backend.post_message.call_args.kwargs["text"]
        row = BotPing.objects.get(idempotency_key="watchdog:doctor-unreachable:subagent-dm-2")
        assert row.status == BotPing.Status.SENT

    def test_no_op_when_nothing_stranded(self) -> None:
        backend = _backend()
        with patch("teatree.core.notify.messaging_from_overlay", return_value=backend):
            assert drain_undelivered_notifies(user_id="U_ME") == (0, 0)
        backend.post_message.assert_not_called()

    def test_still_no_backend_bumps_attempt_and_keeps_row_recoverable_under_cap(self) -> None:
        BotPing.objects.create(
            idempotency_key="watchdog:doctor-unreachable:subagent-dm-3",
            kind=BotPing.Kind.INFO,
            audience=NotifyAudience.ADMIN_DELIVERY.value,
            status=BotPing.Status.NOOP,
            text="still stranded",
        )
        with a_chat_is_set_up(), patch("teatree.core.notify.messaging_from_overlay", return_value=None):
            delivered, total = drain_undelivered_notifies(user_id="U_ME")

        assert (delivered, total) == (0, 1)
        row = BotPing.objects.get(idempotency_key="watchdog:doctor-unreachable:subagent-dm-3")
        assert row.status == BotPing.Status.NOOP
        assert row.attempts == 1
        assert [r.idempotency_key for r in BotPing.recoverable_info()] == ["watchdog:doctor-unreachable:subagent-dm-3"]

    def test_repeated_no_backend_drains_eventually_expire_the_row(self) -> None:
        BotPing.objects.create(
            idempotency_key="watchdog:doctor-unreachable:never-deliverable",
            kind=BotPing.Kind.INFO,
            audience=NotifyAudience.ADMIN_DELIVERY.value,
            status=BotPing.Status.NOOP,
            text="backend never resolves",
        )
        with a_chat_is_set_up(), patch("teatree.core.notify.messaging_from_overlay", return_value=None):
            for _ in range(BotPing.MAX_REDELIVERY_ATTEMPTS + 1):
                drain_undelivered_notifies(user_id="U_ME")

        row = BotPing.objects.get(idempotency_key="watchdog:doctor-unreachable:never-deliverable")
        assert row.status == BotPing.Status.EXPIRED
        assert list(BotPing.recoverable_info()) == []

        backend = _backend()
        with patch("teatree.core.notify.messaging_from_overlay", return_value=backend):
            assert drain_undelivered_notifies(user_id="U_ME") == (0, 0)
        backend.post_message.assert_not_called()

    def test_aged_row_is_expired_without_any_delivery_attempt(self) -> None:
        row = BotPing.objects.create(
            idempotency_key="watchdog:doctor-unreachable:weeks-old",
            kind=BotPing.Kind.INFO,
            audience=NotifyAudience.ADMIN_DELIVERY.value,
            status=BotPing.Status.NOOP,
            text="recorded weeks ago",
        )
        BotPing.objects.filter(pk=row.pk).update(
            posted_at=timezone.now() - BotPing.REDELIVERY_AGE_CUTOFF - timedelta(hours=1),
        )
        backend = _backend()
        with patch("teatree.core.notify.messaging_from_overlay", return_value=backend):
            delivered, total = drain_undelivered_notifies(user_id="U_ME")

        assert (delivered, total) == (0, 0)
        backend.post_message.assert_not_called()
        assert BotPing.objects.get(pk=row.pk).status == BotPing.Status.EXPIRED

    def test_one_failure_does_not_abort_the_drain(self) -> None:
        for key in ("watchdog:doctor-unreachable:strand-a", "watchdog:doctor-unreachable:strand-b"):
            BotPing.objects.create(
                idempotency_key=key,
                kind=BotPing.Kind.INFO,
                audience=NotifyAudience.ADMIN_DELIVERY.value,
                status=BotPing.Status.NOOP,
                text=key,
            )
        backend = _backend()
        backend.post_message.side_effect = [
            {"ok": False, "error": "ratelimited"},
            {"ok": True, "ts": "1700000000.000000"},
        ]
        with patch("teatree.core.notify.messaging_from_overlay", return_value=backend):
            delivered, total = drain_undelivered_notifies(user_id="U_ME")

        assert total == 2
        assert delivered == 1

    def test_failed_delivery_preserves_prior_attempt_count(self) -> None:
        BotPing.objects.create(
            idempotency_key="watchdog:doctor-unreachable:backend-up-send-fails",
            kind=BotPing.Kind.INFO,
            audience=NotifyAudience.ADMIN_DELIVERY.value,
            status=BotPing.Status.NOOP,
            text="backend resolves but the send breaks",
            attempts=3,
        )
        backend = _backend()
        backend.post_message.return_value = {"ok": False, "error": "channel_not_found"}
        with patch("teatree.core.notify.messaging_from_overlay", return_value=backend):
            delivered, total = drain_undelivered_notifies(user_id="U_ME")

        assert (delivered, total) == (0, 1)
        row = BotPing.objects.get(idempotency_key="watchdog:doctor-unreachable:backend-up-send-fails")
        assert row.status == BotPing.Status.FAILED
        assert row.attempts == 4

    def test_failed_delivery_path_eventually_expires_at_the_cap(self) -> None:
        BotPing.objects.create(
            idempotency_key="watchdog:doctor-unreachable:backend-up-always-fails",
            kind=BotPing.Kind.INFO,
            audience=NotifyAudience.ADMIN_DELIVERY.value,
            status=BotPing.Status.NOOP,
            text="send keeps breaking",
        )
        backend = _backend()
        backend.post_message.return_value = {"ok": False, "error": "channel_not_found"}
        with patch("teatree.core.notify.messaging_from_overlay", return_value=backend):
            for _ in range(BotPing.MAX_REDELIVERY_ATTEMPTS + 1):
                drain_undelivered_notifies(user_id="U_ME")

        row = BotPing.objects.get(idempotency_key="watchdog:doctor-unreachable:backend-up-always-fails")
        assert row.status == BotPing.Status.EXPIRED
        assert list(BotPing.recoverable_info()) == []


class TestATextTheAdminRulesRefuseIsHeldNotRetried(TestCase):
    def setUp(self) -> None:
        self.enterContext(patch.object(notify_module, "resolve_user_id", return_value="U0ADMIN"))
        self.enterContext(patch.object(notify_targets, "admin_card_channel", return_value=ADMIN_CHANNEL))
        self.enterContext(patch("teatree.core.send_proxy._safe_allowlist_check", return_value=True))
        self.backend, self.wire = slack_on_a_wire()

    def _send(self, text: str, *, blocks: list[RawAPIDict] | None = None) -> NotifyOutcome:
        return notify_user_outcome(
            text,
            kind=NotifyKind.INFO,
            idempotency_key="rollout-plan",
            audience=NotifyAudience.ADMIN_ESCALATION,
            options=NotifyOptions(
                backend=self.backend, factory_wide=True, linkify=False, requested_push=True, blocks=blocks
            ),
        )

    def test_it_logs_one_error_naming_its_builder_and_the_drain_never_sends_it(self) -> None:
        with self.assertLogs("teatree.core.notify", level="ERROR") as logged:
            for _tick in range(3):
                self._send(_CUT_SHORT)
                drain_undelivered_notifies(backend=self.backend)

        assert self.wire.posts == []
        [error] = logged.output
        assert f"{__name__}._send" in error
        assert BotPing.objects.get(idempotency_key="rollout-plan").status == BotPing.Status.REFUSED

    def test_a_corrected_text_under_the_same_key_goes_out_at_once(self) -> None:
        with self.assertLogs("teatree.core.notify", level="ERROR"):
            refused = self._send(_CUT_SHORT)
        corrected = self._send("The rollout plan for the backup key is ready.")

        assert refused.reason is NotifyReason.REFUSED
        assert corrected.sent
        [post] = self.wire.posts
        assert "The rollout plan for the backup key is ready." in post

    def test_the_same_text_is_tried_once_more_a_day_after_its_refusal(self) -> None:
        with self.assertLogs("teatree.core.notify", level="ERROR") as logged:
            self._send(_CUT_SHORT)
            a_day_ago = timezone.now() - timedelta(days=1, seconds=1)
            BotPing.objects.filter(idempotency_key="rollout-plan").update(posted_at=a_day_ago)
            self._send(_CUT_SHORT)
            self._send(_CUT_SHORT)

        assert self.wire.posts == []
        assert len(logged.output) == 2

    def test_corrected_blocks_under_the_same_key_go_out_at_once(self) -> None:
        body = "The rollout plan is ready."
        invalid: RawAPIDict = {"type": "section", "text": {"type": "mrkdwn", "text": _CUT_SHORT}}
        valid: RawAPIDict = {"type": "section", "text": {"type": "mrkdwn", "text": body}}

        with self.assertLogs("teatree.core.notify", level="ERROR") as logged:
            refused = self._send(body, blocks=[invalid])
            repeated = self._send(body, blocks=[invalid])
        corrected = self._send(body, blocks=[valid])

        assert refused.reason is NotifyReason.REFUSED
        assert repeated.reason is NotifyReason.REFUSED
        assert len(logged.output) == 1
        assert corrected.sent
        [post] = self.wire.posts
        assert body in post

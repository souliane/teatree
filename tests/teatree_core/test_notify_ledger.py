"""Tests for teatree.core.notify_ledger — the notify-egress durable audit ledger."""

from unittest.mock import patch

from django.db import DatabaseError, IntegrityError
from django.db.migrations.loader import MigrationLoader
from django.test import TestCase

from teatree.core.modelkit.notify_policy import DeliveryDetails, NotifyAudience
from teatree.core.models import BotPing, OutboundClaim
from teatree.core.notify_ledger import (
    already_sent_noop,
    claim_delivery_slot,
    finalize_failed,
    finalize_sent,
    maybe_stamp_answered,
    record_noop,
    record_outbound_claim,
    record_pulled,
)
from teatree.core.notify_types import NotifyKind, NotifyOutcome, NotifyReason, RefusedTextError


class ClaimDeliverySlotTests(TestCase):
    KEY = "notify:test:1"

    def test_first_claim_wins_and_a_concurrent_reclaim_stands_down(self) -> None:
        # first caller wins the claim → proceed (None)
        claim = claim_delivery_slot(self.KEY, kind="info", text="hi")
        assert isinstance(claim, int)
        assert BotPing.objects.get(idempotency_key=self.KEY).status == BotPing.Status.SENDING
        # a second claim while SENDING is in-flight → not-sent, named reason
        outcome = claim_delivery_slot(self.KEY, kind="info", text="hi")
        assert isinstance(outcome, NotifyOutcome)
        assert outcome.sent is False
        assert outcome.reason is NotifyReason.CLAIMED_BY_CONCURRENT_TICK

    def test_already_sent_is_an_idempotent_noop(self) -> None:
        claim = claim_delivery_slot(self.KEY, kind="info", text="hi")
        assert isinstance(claim, int)
        finalize_sent(claim_id=claim, channel="C1", posted_ts="1.1", permalink="http://x")
        assert BotPing.objects.get(idempotency_key=self.KEY).status == BotPing.Status.SENT
        # fast read-only idempotency no-op
        noop = already_sent_noop(self.KEY)
        assert noop is not None
        assert noop.sent is True
        assert noop.reason is NotifyReason.ALREADY_SENT
        # claim after SENT is also an already-sent no-op
        again = claim_delivery_slot(self.KEY, kind="info", text="hi")
        assert isinstance(again, NotifyOutcome)
        assert again.sent is True
        assert again.reason is NotifyReason.ALREADY_SENT

    def test_already_sent_noop_is_none_when_nothing_delivered(self) -> None:
        assert already_sent_noop("never-sent-key") is None


class FinalizeFailedTests(TestCase):
    KEY = "notify:test:fail"

    def test_finalize_failed_stamps_the_sending_row_recoverable(self) -> None:
        claim = claim_delivery_slot(self.KEY, kind="info", text="hi")
        assert isinstance(claim, int)
        finalize_failed(claim_id=claim, error="delivery rejected")
        row = BotPing.objects.get(idempotency_key=self.KEY)
        assert row.status == BotPing.Status.FAILED
        assert row.error_message == "delivery rejected"

    def test_refusal_logs_the_reason_without_the_refused_text(self) -> None:
        claim = claim_delivery_slot(self.KEY, kind="info", text="message")
        assert isinstance(claim, int)

        with self.assertLogs("teatree.core.notify", level="ERROR") as logs:
            finalize_failed(claim_id=claim, error=RefusedTextError("example#42 names work by number"))

        assert BotPing.objects.get(idempotency_key=self.KEY).status == BotPing.Status.REFUSED
        assert all("example#42" not in line for line in logs.output)


class RollingDeliverySchemaTests(TestCase):
    def test_the_previous_workers_insert_uses_the_database_default(self) -> None:
        previous = MigrationLoader(None).project_state([("core", "0013_review_assignment_mention_dispatch")])
        previous.apps.get_model("core", "BotPing").objects.create(idempotency_key="notify:previous")

        assert BotPing.objects.get(idempotency_key="notify:previous").blocks_digest == ""


class RecordNoopTests(TestCase):
    def test_record_noop_writes_a_noop_row_naming_the_reason(self) -> None:
        record_noop(
            idempotency_key="notify:noop:1",
            kind=NotifyKind.INFO,
            text="undelivered",
            reason=NotifyReason.NO_MESSAGING_BACKEND,
            details=DeliveryDetails(audience=NotifyAudience.ADMIN_ESCALATION.value),
        )
        row = BotPing.objects.get(idempotency_key="notify:noop:1")
        assert row.status == BotPing.Status.NOOP
        assert row.error_message == NotifyReason.NO_MESSAGING_BACKEND.detail


class RecordPulledTests(TestCase):
    def test_record_pulled_writes_a_pulled_row_verbatim(self) -> None:
        record_pulled(
            idempotency_key="pr_sweep_aged_skip:notify:pulled:1",
            kind=NotifyKind.INFO,
            text="PR skipped again",
            audience=NotifyAudience.ADMIN_ESCALATION,
        )
        row = BotPing.objects.get(idempotency_key="pr_sweep_aged_skip:notify:pulled:1")
        assert row.status == BotPing.Status.PULLED
        assert row.text == "PR skipped again"
        assert row.audience == NotifyAudience.ADMIN_ESCALATION.value

    def test_a_database_error_is_swallowed_never_raised(self) -> None:
        with patch("teatree.core.models.BotPing.record_pulled", side_effect=DatabaseError("locked")):
            record_pulled(
                idempotency_key="pr_sweep_aged_skip:notify:pulled:2",
                kind=NotifyKind.INFO,
                text="never lands",
                audience=NotifyAudience.ADMIN_ESCALATION,
            )
        assert not BotPing.objects.filter(idempotency_key="pr_sweep_aged_skip:notify:pulled:2").exists()

    def test_a_concurrent_pull_of_the_same_key_is_an_integrity_race_noop(self) -> None:
        """A second writer's INSERT losing the unique-key race must not raise."""
        with patch("teatree.core.models.BotPing.objects.get_or_create", side_effect=IntegrityError("dup")):
            record_pulled(
                idempotency_key="pr_sweep_aged_skip:notify:pulled:race",
                kind=NotifyKind.INFO,
                text="second writer loses the race",
                audience=NotifyAudience.ADMIN_ESCALATION,
            )
        assert not BotPing.objects.filter(idempotency_key="pr_sweep_aged_skip:notify:pulled:race").exists()


class MaybeStampAnsweredTests(TestCase):
    def test_a_non_answer_key_is_a_noop(self) -> None:
        with patch("teatree.core.models.PendingChatInjection.agent_answered_question") as stamp:
            maybe_stamp_answered(idempotency_key="info-not-an-answer", answering_slack_ts="")
        stamp.assert_not_called()

    def test_the_answer_key_convention_stamps_the_extracted_ts(self) -> None:
        with patch("teatree.core.models.PendingChatInjection.agent_answered_question") as stamp:
            maybe_stamp_answered(idempotency_key="answer-abc-1700000000.0001", answering_slack_ts="")
        stamp.assert_called_once_with("1700000000.0001")

    def test_an_explicit_ts_kwarg_wins_over_the_key(self) -> None:
        with patch("teatree.core.models.PendingChatInjection.agent_answered_question") as stamp:
            maybe_stamp_answered(idempotency_key="answer-abc-1700000000.0001", answering_slack_ts="1800000000.0002")
        stamp.assert_called_once_with("1800000000.0002")


class LedgerFailClosedTests(TestCase):
    def test_already_sent_noop_fails_closed_on_a_database_error(self) -> None:
        with patch.object(BotPing.objects, "filter", side_effect=DatabaseError("db locked")):
            outcome = already_sent_noop("some-key")
        assert isinstance(outcome, NotifyOutcome)
        assert outcome.sent is False
        assert outcome.reason is NotifyReason.LEDGER_UNAVAILABLE

    def test_claim_delivery_slot_fails_closed_on_a_database_error(self) -> None:
        with patch.object(BotPing, "claim_delivery", side_effect=DatabaseError("db locked")):
            outcome = claim_delivery_slot("k", kind="info", text="hi")
        assert isinstance(outcome, NotifyOutcome)
        assert outcome.reason is NotifyReason.LEDGER_UNAVAILABLE


class RecordOutboundClaimNeverRaisesTests(TestCase):
    def test_an_integrity_race_is_swallowed(self) -> None:
        with patch.object(OutboundClaim.objects, "get_or_create", side_effect=IntegrityError("dup")):
            record_outbound_claim(idempotency_key="k", target_url="u", channel="C1", posted_ts="1.1")
        # never-raise contract: the row simply is not written
        assert not OutboundClaim.objects.filter(idempotency_key="k").exists()

    def test_an_unexpected_error_is_swallowed(self) -> None:
        with patch.object(OutboundClaim.objects, "get_or_create", side_effect=ValueError("boom")):
            record_outbound_claim(idempotency_key="k2", target_url="u", channel="C1", posted_ts="1.1")
        assert not OutboundClaim.objects.filter(idempotency_key="k2").exists()


class SentRowsCarryTheirSlackTsTests(TestCase):
    KEY = "notify:test:ts"

    def test_a_claim_on_a_sent_key_returns_the_original_channel_and_ts(self) -> None:
        claim = claim_delivery_slot(self.KEY, kind="info", text="hi")
        assert isinstance(claim, int)
        finalize_sent(claim_id=claim, channel="C1", posted_ts="1.1", permalink="http://x")

        outcome = claim_delivery_slot(self.KEY, kind="info", text="hi")

        assert isinstance(outcome, NotifyOutcome)
        assert (outcome.sent, outcome.reason, outcome.channel, outcome.ts) == (
            True,
            NotifyReason.ALREADY_SENT,
            "C1",
            "1.1",
        )

    def test_a_sent_row_without_a_ts_is_not_already_sent(self) -> None:
        BotPing.objects.create(idempotency_key=self.KEY, kind="info", status=BotPing.Status.SENT, text="hi")

        assert already_sent_noop(self.KEY) is None
        claim = claim_delivery_slot(self.KEY, kind="info", text="hi")
        assert isinstance(claim, int)
        assert BotPing.objects.get(idempotency_key=self.KEY).status == BotPing.Status.SENDING

    def test_a_sent_row_without_a_ts_is_redelivered_by_the_drain(self) -> None:
        BotPing.objects.create(
            idempotency_key=self.KEY, kind="info", status=BotPing.Status.SENT, text="hi", audience="owner_delivery"
        )

        assert [row.idempotency_key for row in BotPing.recoverable_info()] == [self.KEY]

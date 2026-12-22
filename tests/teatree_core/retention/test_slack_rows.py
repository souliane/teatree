"""Slack retention keeps unresolved work and notification dedup metadata."""

import datetime as dt

from django.test import TestCase
from django.utils import timezone

from teatree.core.models import BotPing, ConfigSetting, DmContext, PendingChatInjection, RedCardSignal, SendAudit
from teatree.core.retention.prune import RetentionPlan, TableRetention, apply_retention, plan_retention


class SlackRowsRetentionTestCase(TestCase):
    def test_null_owner_setting_preserves_unresolved_rows(self) -> None:
        now = timezone.now()
        ConfigSetting.objects.set_value("overlays", {"ov": {"slack_user_id": None}})
        row = PendingChatInjection.record(
            channel="D1", slack_ts="owner", text="unresolved", overlay="ov", context=DmContext(user_id="U_OWNER")
        )
        PendingChatInjection.objects.filter(pk=row.pk).update(received_at=now - dt.timedelta(days=31))

        apply_retention(now=now)

        assert PendingChatInjection.objects.filter(pk=row.pk).exists()

    def test_old_colleague_rows_are_pruned_without_retiring_owner_work(self) -> None:
        now = timezone.now()
        old = now - dt.timedelta(days=31)
        ConfigSetting.objects.set_value("overlays", {"ov": {"slack_user_id": "U_OWNER"}})
        owner = PendingChatInjection.record(
            channel="D1", slack_ts="owner", text="owner work", overlay="ov", context=DmContext(user_id="U_OWNER")
        )
        colleague = PendingChatInjection.record(
            channel="D1", slack_ts="colleague", text="foreign text", overlay="ov", context=DmContext(user_id="U_OTHER")
        )
        unknown = PendingChatInjection.record(
            channel="D1",
            slack_ts="unknown",
            text="unattributed",
            overlay="unknown",
            context=DmContext(user_id="U_OTHER"),
        )
        PendingChatInjection.objects.filter(pk__in=[owner.pk, colleague.pk, unknown.pk]).update(received_at=old)

        apply_retention(now=now)

        assert set(PendingChatInjection.objects.values_list("pk", flat=True)) == {owner.pk, unknown.pk}

    def test_only_replied_old_dms_and_sent_old_text_are_pruned(self) -> None:
        now = timezone.now()
        old = now - dt.timedelta(days=31)
        old_text = now - dt.timedelta(days=8)
        replied = PendingChatInjection.record(channel="D1", slack_ts="1.0", text="done")
        unanswered = PendingChatInjection.record(channel="D1", slack_ts="2.0", text="open")
        PendingChatInjection.objects.filter(pk__in=[replied.pk, unanswered.pk]).update(received_at=old)
        PendingChatInjection.objects.filter(pk=replied.pk).update(loop_replied_at=old)
        sent = BotPing.objects.create(
            idempotency_key="sent-8d",
            kind=BotPing.Kind.INFO,
            status=BotPing.Status.SENT,
            text="private content",
            error_message="keep metadata",
            posted_at=old_text,
        )
        unsent = BotPing.objects.create(
            idempotency_key="failed-8d",
            kind=BotPing.Kind.INFO,
            status=BotPing.Status.FAILED,
            text="retry content",
            posted_at=old_text,
        )

        planned = plan_retention(now=now)
        assert {(lane.table, lane.rows, lane.compacted) for lane in planned.tables} >= {
            ("PendingChatInjection", 1, 0),
            ("BotPing (sent text)", 0, 1),
        }
        assert PendingChatInjection.objects.count() == 2
        assert BotPing.objects.get(pk=sent.pk).text == "private content"

        apply_retention(now=now)

        assert list(PendingChatInjection.objects.values_list("pk", flat=True)) == [unanswered.pk]
        sent.refresh_from_db()
        unsent.refresh_from_db()
        assert (sent.text, sent.error_message, sent.status) == ("", "keep metadata", BotPing.Status.SENT)
        assert unsent.text == "retry content"


def _sent(summary: str, *, age_days: int) -> SendAudit:
    return SendAudit.objects.create(
        channel=SendAudit.Channel.SLACK,
        destination="C1",
        action="post",
        allowlist_verdict=SendAudit.Verdict.ALLOWED,
        payload_summary=summary,
        created_at=timezone.now() - dt.timedelta(days=age_days),
    )


def _signal(slack_ts: str, *, state: str, age_days: int) -> RedCardSignal:
    return RedCardSignal.objects.create(
        channel="C1",
        slack_ts=slack_ts,
        signal_kind=RedCardSignal.Kind.RED_CARD_TEXT,
        user_id="U_OWNER",
        offending_message_text="what the message said",
        signal_text="RED CARD",
        state=state,
        observed_at=timezone.now() - dt.timedelta(days=age_days),
    )


class SentSummaryRetentionTestCase(TestCase):
    def test_an_old_send_keeps_its_audit_row_and_loses_the_copied_text(self) -> None:
        old, recent = _sent("the words that went out", age_days=31), _sent("still under review", age_days=2)

        assert _lane(plan_retention(), "SendAudit (sent text)").compacted == 1
        applied = _lane(apply_retention(), "SendAudit (sent text)")

        assert (applied.compacted, applied.rows) == (1, 0)
        old.refresh_from_db()
        recent.refresh_from_db()
        assert (old.payload_summary, old.destination, old.allowlist_verdict) == ("", "C1", SendAudit.Verdict.ALLOWED)
        assert recent.payload_summary == "still under review"
        assert _lane(apply_retention(), "SendAudit (sent text)").compacted == 0


class RedCardTextRetentionTestCase(TestCase):
    def test_an_old_settled_signal_keeps_its_coordinates_and_loses_the_message_text(self) -> None:
        settled = _signal("1.0", state=RedCardSignal.State.RESOLVED, age_days=31)
        filed = _signal("2.0", state=RedCardSignal.State.ISSUE_FILED, age_days=31)
        waiting = _signal("3.0", state=RedCardSignal.State.PENDING, age_days=31)
        recent = _signal("4.0", state=RedCardSignal.State.RESOLVED, age_days=2)

        assert _lane(plan_retention(), "RedCardSignal (message text)").compacted == 2
        assert _lane(apply_retention(), "RedCardSignal (message text)").compacted == 2

        for row in (settled, filed, waiting, recent):
            row.refresh_from_db()
        assert {(row.offending_message_text, row.signal_text) for row in (settled, filed)} == {("", "")}
        assert (settled.channel, settled.slack_ts, settled.user_id) == ("C1", "1.0", "U_OWNER")
        assert {row.signal_text for row in (waiting, recent)} == {"RED CARD"}
        assert _lane(apply_retention(), "RedCardSignal (message text)").compacted == 0


def _lane(plan: RetentionPlan, table: str) -> TableRetention:
    (lane,) = (row for row in plan.tables if row.table == table)
    return lane

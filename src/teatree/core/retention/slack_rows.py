"""Retention predicates for old Slack DM rows and sent notification text."""

import datetime as dt

from django.db import models

from teatree.core.models import BotPing, DashboardPost, PendingChatInjection, RedCardSignal, SendAudit
from teatree.core.retention.owner_registry import configured_slack_owner_ids
from teatree.core.send_proxy import PRIVATE_JUDGMENT_DESTINATION_PREFIX

DM_RETENTION_DAYS = 30
SENT_TEXT_RETENTION_DAYS = 7
LONG_PAYLOAD_RETENTION_DAYS = 30


def pending_rows(cutoff: dt.datetime) -> models.QuerySet:
    old_rows = PendingChatInjection.objects.filter(received_at__lt=cutoff)
    foreign = models.Q(pk__in=[])
    for overlay, owner_id in configured_slack_owner_ids().items():
        foreign |= models.Q(overlay=overlay) & ~models.Q(user_id=owner_id)
    return old_rows.filter(models.Q(loop_replied_at__isnull=False) | foreign)


def dashboard_post_rows(cutoff: dt.datetime) -> models.QuerySet:
    return DashboardPost.objects.filter(posted_at__lt=cutoff)


def sent_text_rows(cutoff: dt.datetime) -> models.QuerySet:
    long_payload_cutoff = cutoff - dt.timedelta(days=LONG_PAYLOAD_RETENTION_DAYS - SENT_TEXT_RETENTION_DAYS)
    return BotPing.objects.sent_text_prunable(cutoff).filter(posted_at__gte=long_payload_cutoff)


def blank_sent_text(rows: models.QuerySet) -> int:
    return rows.update(text="")


def sent_summary_rows(cutoff: dt.datetime) -> models.QuerySet:
    sent = SendAudit.objects.exclude(destination__startswith=PRIVATE_JUDGMENT_DESTINATION_PREFIX)
    return sent.filter(created_at__lt=cutoff).exclude(payload_summary="")


def blank_sent_summaries(rows: models.QuerySet) -> int:
    return rows.update(payload_summary="")


def settled_signal_rows(cutoff: dt.datetime) -> models.QuerySet:
    settled = RedCardSignal.objects.filter(
        state__in=(RedCardSignal.State.ISSUE_FILED, RedCardSignal.State.RESOLVED), observed_at__lt=cutoff
    )
    return settled.exclude(offending_message_text="", signal_text="")


def blank_signal_text(rows: models.QuerySet) -> int:
    return rows.update(offending_message_text="", signal_text="")

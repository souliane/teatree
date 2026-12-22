"""The deploy check that proves the filer works: a worker filed the first admin message since it started."""

import datetime as dt

from django.utils import timezone

from teatree.box_probe.box_probe_rows import State
from teatree.ops.models.owner_ask_dispatch import filing_workers_of
from teatree.ops.models.owner_ask_message import Disposition, OwnerAskMessage
from teatree.owner_asks.filing import filing_off_reason, filing_started_at
from teatree.owner_asks.owner_ask_settings import LOOP_ENABLED, loop_enabled, stall_after_minutes


def _first_needing_a_filer(since: dt.datetime) -> OwnerAskMessage | None:
    captured = (
        OwnerAskMessage.objects.eligible_for_automatic_filing()
        .filter(captured_at__gte=since)
        .exclude(disposition=Disposition.CARD_ANSWER)
        .order_by("captured_at", "pk")
    )
    return next(
        (
            message
            for message in captured
            if message.disposition == Disposition.UNFILED or filing_workers_of(message.pk).exists()
        ),
        None,
    )


def owner_message_filing_verdict(now: dt.datetime | None = None) -> tuple[State, str]:
    """OK once a worker filed the first message needing one; red when filing cannot start or that message stalled."""
    if off := filing_off_reason():
        return State.RED, f"{off}, so no admin message is filed"
    if not loop_enabled():
        return State.RED, f"{LOOP_ENABLED} is false, so an ask filed from an admin's message gets no worker"
    since = filing_started_at()
    if since is None or (first := _first_needing_a_filer(since)) is None:
        return State.WARN, "no admin message needing a filer captured since the filer started; the first one proves it"
    if first.disposition != Disposition.UNFILED:
        return (
            State.OK,
            f"message {first.pk}, the first since the filer started, was filed by its worker as {first.disposition}",
        )
    waited = (now or timezone.now()) - first.captured_at
    if waited > dt.timedelta(minutes=stall_after_minutes()):
        minutes = int(waited.total_seconds() // 60)
        return State.RED, f"message {first.pk}, the first since the filer started, is still unfiled after {minutes} min"
    return State.WARN, f"message {first.pk}, the first since the filer started, waits for its filer"

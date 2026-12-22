"""Inbound Slack DMs and owner mentions: record, wake the answer cycle, and the listener-downtime catch-up wiring.

The composition root the receiver (``t3 slack listen``) and the inbox mini-loop share.
The receiver's ``backends`` layer cannot reach this orchestration layer, so both
callables it needs — the per-event ``on_event`` and the hello ``on_connect`` — are
injected from here.
"""

import logging
from dataclasses import replace
from datetime import UTC, datetime

from teatree.backends.slack.receiver import DeliveredEvents
from teatree.backends.slack.self_identity import is_on_behalf_posted
from teatree.core.backend_factory import messaging_from_overlay
from teatree.core.backend_registry import slack_owner_dm_only_pinned
from teatree.core.models import IncomingEvent, PendingChatInjection
from teatree.core.views._webhook_persistence import IngestionRecord, ingest
from teatree.loop.job_identity import _ScannerJob
from teatree.loop.owner_identity import OwnerDmOnly
from teatree.loop.scanners.slack_dm_recorder import SlackDmRecorder, is_answer_cycle_message
from teatree.loop.scanners.slack_mentions import SlackMentionsScanner
from teatree.loops.slack_catchup_job import CatchUpState, SlackCatchUpJob, run_catch_up
from teatree.loops.timer_reconciler import wake_slack_answer
from teatree.types import ts_seconds

logger = logging.getLogger(__name__)

#: Memoised per overlay while its messaging client stands, so a DM does not re-probe the bot's identity.
_dm_recorders: dict[str, SlackDmRecorder] = {}


def _dm_recorder(overlay: str) -> SlackDmRecorder | None:
    """The recorder for *overlay*; an unresolvable backend is NOT memoised, so it is re-probed next time."""
    recorder = _dm_recorders.get(overlay)
    backend = messaging_from_overlay(overlay or None)
    if backend is None:
        return recorder
    if recorder is None or recorder.backend is not backend:
        recorder = SlackDmRecorder(backend=backend, overlay=overlay)
        _dm_recorders[overlay] = recorder
    return recorder


def reset_dm_recorders() -> None:
    """Drop the per-overlay recorders. Test-only: a recorder outlives ``reset_backend_caches``."""
    _dm_recorders.clear()


def admits_slack_input(overlay: str, item: dict) -> bool:
    """The listener's admission rule: every input without the owner-DM pin, only the owner's DM input under it."""
    if not slack_owner_dm_only_pinned():
        return True
    return OwnerDmOnly(messaging_from_overlay(overlay or None)).admits_before_disk(item, pinned=True)


def _is_not_admitted(overlay: str, event: dict) -> bool:
    recorder = _dm_recorder(overlay)
    return recorder is not None and not recorder.admits(event)


def record_slack_dm(overlay: str, event: dict) -> bool:
    """Record a DM, a mention or an admin card reply; ``True`` only when a NEW row was written.

    The recorder keeps a mention only when an admin wrote it.
    """
    recorder = _dm_recorder(overlay)
    if recorder is None:
        logger.warning("No slack backend for overlay %r — the inbox drain will record this message", overlay)
        return False
    if not is_answer_cycle_message(event, recorder.backend):
        return False
    # The durable queue drain owns ignored-event diagnostics after this live attempt.
    recorded = recorder.record_events([event], log_ignored=False) > 0
    _ledger_recorded_message(overlay, event)
    return recorded


def _occurred_at(slack_ts: str) -> datetime | None:
    try:
        return datetime.fromtimestamp(ts_seconds(slack_ts, strict=True), tz=UTC)
    except (ValueError, OverflowError, OSError):
        return None


def _ledger_record(row: PendingChatInjection) -> IngestionRecord:
    return IngestionRecord(
        source=IncomingEvent.Source.SLACK,
        idempotency_key=f"slack:{row.channel}:{row.slack_ts}",
        actor=row.user_id,
        channel_ref=row.channel,
        thread_ref=row.thread_ts,
        body=row.text,
        event_name="app_mention" if row.bot_mention else "message.im",
        origin=IncomingEvent.Origin.RELAY,
        occurred_at=_occurred_at(row.slack_ts),
        settled=True,
    )


def _ledger_recorded_message(overlay: str, event: dict) -> None:
    """Mirror a recorded message into the event ledger, keyed on channel and ts so a catch-up delivery is a duplicate.

    The ledger row is born settled: the answer cycle consumes ``PendingChatInjection``, so the generic drain has
    nothing to do with it. A ledger failure never costs the row or the wake.
    """
    ts = str(event.get("ts") or event.get("event_ts") or "")
    row = PendingChatInjection.objects.filter(
        overlay=overlay, channel=str(event.get("channel") or ""), slack_ts=ts
    ).first()
    if row is None:
        return
    try:
        ingest(_ledger_record(row))
    except Exception:
        logger.warning("Slack message %s was recorded but not ledgered", ts, exc_info=True)


def record_and_wake_slack_answer(overlay: str, event: dict) -> None:
    """Record an inbound DM or admin mention, then enqueue an immediate Slack-answer wake.

    Recording FIRST is what makes the wake worth firing: the answer cycle reads
    ``PendingChatInjection.loop_unreplied()``, so a wake that lands before the row
    finds an empty queue and stops without re-arming. An event of ANY type the recorder does not admit (a mention by
    anyone but an admin, a non-message, or anything while no owner id is configured) records no row and wakes nothing.
    Nothing is posted to Slack here.
    """
    if _is_not_admitted(overlay, event):
        logger.info("Ignored non-admin or unverified Slack event for overlay %s (type=%s)", overlay, event.get("type"))
        return
    recorded = record_slack_dm(overlay, event)
    unanswered = event.get("channel_type") != "im" or is_on_behalf_posted(event)
    if not recorded and event.get("type") == "message" and unanswered:
        return
    wake_slack_answer.enqueue()


def catch_up_on_connect(overlay: str, alive_at: float, seen: DeliveredEvents | None = None) -> None:
    """The receiver's hello hook; raises when the pass is refused, so the serve loop retries it."""
    state = CatchUpState.load(overlay)
    seen = seen or DeliveredEvents()
    seen.update(state.seen.as_mapping())
    for _ in run_catch_up(
        overlay,
        alive_at=max(alive_at, state.caught_up_at) if state.caught_up_at is not None else alive_at,
        seen=seen,
        record_dm=record_slack_dm,
        wake=wake_slack_answer.enqueue,
    ):
        CatchUpState.save_memo(overlay, seen.as_mapping())
    seen.on_delivery(lambda values: CatchUpState.save_memo(overlay, values))


def slack_catch_up_job(overlay: str) -> SlackCatchUpJob:
    return SlackCatchUpJob(overlay=overlay, record=record_slack_dm, wake=wake_slack_answer.enqueue)


def wake_on_record(jobs: list[_ScannerJob]) -> list[_ScannerJob]:
    """*jobs* with each mention scanner's drain waking the Slack-answer cycle for every reply it records."""
    return [
        replace(job, scanner=replace(job.scanner, wake=wake_slack_answer.enqueue))
        if isinstance(job.scanner, SlackMentionsScanner)
        else job
        for job in jobs
    ]

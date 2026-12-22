"""Scan Slack mentions and DMs drained from the Socket Mode JSONL queue."""

import logging
from collections.abc import Callable
from dataclasses import dataclass, field

from teatree.backends.slack import receiver
from teatree.backends.slack.queue_slice import MAX_RECORD_ATTEMPTS, SlicedQueue, retried
from teatree.core.backend_protocols import MessagingBackend
from teatree.core.models.pending_chat_injection import PendingChatInjection
from teatree.core.models.review_assignment import ReviewAssignment
from teatree.loop.owner_identity import asker_level, reaches_the_answer_cycle
from teatree.loop.review_claim_signals import mention_dispatch_receipt
from teatree.loop.scanners.base import PartialScanError, ScanSignal, SignalPayload
from teatree.loop.scanners.scan_deadline import current_scan_deadline
from teatree.loop.scanners.slack_dm_recorder import SlackDmRecorder, is_answer_cycle_message, is_app_mention
from teatree.loop.scanners.slack_review_intent import record_mention_intent, review_intent_signal
from teatree.types import AskerLevel, RawAPIDict

logger = logging.getLogger(__name__)

SLICE_EVENTS = 25


def _ts(event: RawAPIDict) -> str:
    ts = event.get("ts") or event.get("event_ts")
    return ts if isinstance(ts, str) else ""


def _text(event: RawAPIDict) -> str:
    text = event.get("text")
    return text if isinstance(text, str) else ""


def _channel(event: RawAPIDict) -> str:
    channel = event.get("channel")
    return channel if isinstance(channel, str) else ""


def _resolve_permalink(backend: MessagingBackend, channel: str, ts: str) -> str:
    """Return ``backend.get_permalink`` result, or empty on any failure.

    The statusline renderer needs a clickable Slack URL but a transient
    Slack outage must not break statusline rendering — fall back to the
    bare ``ts`` label when the lookup fails.
    """
    if not channel or not ts:
        return ""
    try:
        return backend.get_permalink(channel=channel, ts=ts)
    except Exception:  # noqa: BLE001 — permalink is decoration, never a hard failure
        return ""


@dataclass(frozen=True, slots=True)
class _RecordedMessage:
    event: RawAPIDict
    assignment: ReviewAssignment | None
    ask_read: bool = True


@dataclass(slots=True)
class SlackMentionsScanner:
    """Surface ``app_mention`` and ``message.im`` events queued by Socket Mode.

    Each eligible request records a review assignment under its sender's id and carries the resolved merge
    request URL to the dispatcher. Other admin messages still reach the loop through their ordinary signal.

    Each drained DM, and each drained or polled owner mention, is also recorded (idempotently) as a
    ``PendingChatInjection`` row, so one whose live record failed — the receiver writes the JSONL
    line first — still reaches the answer cycle. The drain takes at most ``slice_events``
    records per tick, none once the tick deadline is within the record reserve, and moves a durable
    cursor after each one, so a tick that reaches its deadline is continued by the next one. An unreadable review
    request is requeued before its cursor moves, at most ``MAX_RECORD_ATTEMPTS`` times. Recorded asks are offered
    again until the reviewer lane covers them.
    The mention poll and display permalinks run after the drain.
    ``wake`` fires for every recorded
    reply still awaiting the answer cycle, so a reply whose tick stopped before the wake is woken
    by the next one, and one the cycle already answered is not.
    """

    backend: MessagingBackend
    overlay: str = ""
    name: str = "slack_mentions"
    slice_events: int = SLICE_EVENTS
    wake: Callable[[], object] | None = None
    _recorder: SlackDmRecorder | None = field(default=None, init=False, repr=False)

    def scan(self) -> list[ScanSignal]:
        mentions: list[_RecordedMessage] = []
        dms: list[_RecordedMessage] = []
        self._drain_slice(mentions, dms)
        failure = self._poll_mentions_into(mentions)
        signals = [
            signal
            for mention, events in ((True, mentions), (False, dms))
            for message in events
            if (signal := self._message_signal(message, mention=mention)) is not None
        ]
        offered = {signal.payload.get("review_assignment_id") for signal in signals} - {None}
        pending = ReviewAssignment.objects.filter(
            overlay=self.overlay, mention_dispatch=ReviewAssignment.MentionDispatch.PENDING
        )
        signals.extend(review_intent_signal(row, overlay=self.overlay) for row in pending.exclude(pk__in=offered))
        if failure:
            raise PartialScanError(scanner=self.name, detail=failure, signals=signals)
        return signals

    def _message_signal(self, message: _RecordedMessage, *, mention: bool) -> ScanSignal | None:
        event = message.event
        assignment = message.assignment
        admin = asker_level(event.get("user"), self.backend) is AskerLevel.ADMIN
        if not (admin or assignment):
            return None
        ts = _ts(event)
        payload: SignalPayload = {"ts": ts, "event": event}
        if assignment is not None:
            payload.update(mr_url=assignment.mr_url, overlay=self.overlay, **mention_dispatch_receipt(assignment))
        if mention:
            return ScanSignal(kind="slack.mention", summary=f"Mention {ts}: {_text(event)[:80]}", payload=payload)
        payload["permalink"] = _resolve_permalink(self.backend, _channel(event), ts)
        return ScanSignal(kind="slack.dm", summary=f"DM {ts}: {_text(event)[:80]}", payload=payload)

    def _poll_mentions_into(self, mentions: list[_RecordedMessage]) -> str:
        try:
            polled = [
                event
                for event in self.backend.fetch_mentions()
                if reaches_the_answer_cycle(event, self.backend, mention=True)
            ]
        except Exception as exc:
            logger.exception("Slack mention poll failed; the drained replies are already recorded")
            return f"{type(exc).__name__}: {exc}"
        mentions.extend(
            message for event in polled if (message := self._record_message(event, mention=True)) and message.ask_read
        )
        return ""

    def _drain_slice(self, mentions: list[_RecordedMessage], dms: list[_RecordedMessage]) -> None:
        """Fold one slice of this overlay's queued Socket Mode events into the mention/DM lists.

        A record is passed over only once it is handled, so a failed record stays queued. A record of a
        SIBLING overlay is already in that overlay's own queue, which its scanner drains under its own lock.
        Which mention or DM is kept is :func:`~teatree.loop.owner_identity.reaches_the_answer_cycle`'s answer,
        the same one the live path reads. ``reaction_added`` events land in ``slack-reactions.jsonl``
        (drained by ``SlackReviewIntentScanner``) and never reach here.
        While the bot identity is unresolved the slice stops at that record, so it keeps its place.
        """
        queue = SlicedQueue(receiver.default_queue_path()).for_overlay(self.overlay)
        with queue.slice(self.slice_events, deadline=current_scan_deadline()) as taken:
            for entry in taken:
                queued = entry.record
                event = queued.get("event", {})
                mention = is_app_mention(event)
                if not (
                    is_answer_cycle_message(event, self.backend)
                    and reaches_the_answer_cycle(event, self.backend, mention=mention)
                ):
                    queue.advance(entry)
                    continue
                message = self._record_message(event, mention=mention)
                if message is None and self.recorder.awaits_identity:
                    return
                if message is None:
                    queue.requeue(queued)
                elif message.ask_read:
                    (mentions if mention else dms).append(message)
                elif (again := retried(queued)) is not None:
                    queue.requeue(again)
                else:
                    logger.warning("Slack ask %s ends unread after %d attempts", _ts(event), MAX_RECORD_ATTEMPTS)
                    (mentions if mention else dms).append(message)
                queue.advance(entry)

    @property
    def recorder(self) -> SlackDmRecorder:
        if self._recorder is None:
            self._recorder = SlackDmRecorder(backend=self.backend, overlay=self.overlay)
        return self._recorder

    def _record_event(self, event: RawAPIDict) -> bool:
        """Record *event*; ``False`` when it must be retried."""
        try:
            self.recorder.record_events([event])
        except Exception:
            logger.exception("Failed to record drained DM %s", _ts(event))
            return False
        if self.recorder.retry_events:
            return False
        if self.wake is not None and self._awaits_the_answer_cycle(event):
            self._wake_answer_cycle(self.wake)
        return True

    def _awaits_the_answer_cycle(self, event: RawAPIDict) -> bool:
        return PendingChatInjection.loop_unreplied(overlay=self.overlay).filter(slack_ts=_ts(event)).exists()

    @staticmethod
    def _wake_answer_cycle(wake: Callable[[], object]) -> None:
        try:
            wake()
        except Exception:
            logger.warning("Slack-answer wake failed; the cadence cycle will answer", exc_info=True)

    def _record_message(self, event: RawAPIDict, *, mention: bool) -> _RecordedMessage | None:
        if not self._record_event(event):
            return None
        try:
            row = record_mention_intent(event, backend=self.backend, overlay=self.overlay, mention=mention)
        except Exception:
            logger.exception("Failed to record review intent for message %s", _ts(event))
            return _RecordedMessage(event=event, assignment=None, ask_read=False)
        return _RecordedMessage(event=event, assignment=row)

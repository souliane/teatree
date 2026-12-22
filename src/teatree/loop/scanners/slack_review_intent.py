"""Reaction-driven review auto-assign + emoji feedback loop.

The scanner watches Slack ``reaction_added`` and ``app_mention`` events for
the user-id configured on the messaging backend. When the underlying message
references an MR/PR URL, the scanner:

* persists one :class:`ReviewAssignment` row idempotent on
    ``(overlay, mr_url, user_id)`` — the canonical "user wants to review this"
    ledger;
* emits a single ``slack.review_intent`` signal that the dispatcher routes
    to the ``t3:reviewer`` agent — the maker/checker boundary is preserved
    because the reviewer agent runs as a separate dispatch from whatever
    produced the Slack message.

No claim reaction is posted at discovery time. A ``:eyes:`` reaction is a
*claim* on a colleague's review and must appear only when a review is DONE,
never the moment t3 first sees the request. The review-intent
signals are also passed through :func:`teatree.loop.review_claim_signals.filter_review_intent_signals`
so a *stopped* review loop queues none of them.

Mirrors :class:`teatree.loop.scanners.slack_dm_recorder.SlackDmRecorder`:
durable idempotent persistence, single-signal emission, no agent
invocation here (the dispatcher routes signals to agents). The
reviewed is approved by t3 — it advances ledger rows to ``approved`` so
the audit trail captures the full reaction → review → approval cycle.
The ``:white_check_mark:`` Slack reaction comes only from the forge's
approvals (``OutcomeReactor.sync_approval_check``).
"""

import logging
from dataclasses import dataclass, field

from teatree.backends.slack.queue_slice import MAX_RECORD_ATTEMPTS, retried
from teatree.core.backend_protocols import MessagingBackend
from teatree.core.modelkit.merge_order import review_clauses
from teatree.core.models import ReviewAssignment, ReviewIntent
from teatree.core.review.review_route import mr_url_is_reviewed_by_factory
from teatree.loop.owner_identity import OwnerDmOnly, asker_level, reaches_the_answer_cycle
from teatree.loop.review_claim_signals import filter_review_intent_signals, mention_dispatch_receipt
from teatree.loop.scanners.base import ScanSignal
from teatree.loop.scanners.slack_dm_recorder import is_app_mention
from teatree.loop.scanners.slack_self_ack import SlackSelfAckReactor, reaction_item
from teatree.loop.scanners.slack_self_filter import is_on_behalf_posted
from teatree.types import AskerLevel, RawAPIDict
from teatree.url_classify import first_pr_url
from teatree.utils.slack_links import without_bot_mention

logger = logging.getLogger(__name__)


def _mr_url_in_review_scope(text: str, *, overlay: str) -> str:
    """The first MR/PR URL in *text*, or ``""`` when it names none or names a repo the factory reviews itself."""
    mr_url = first_pr_url(text)
    return "" if mr_url_is_reviewed_by_factory(mr_url, overlay_name=overlay) else mr_url


def _mr_url_asked(text: str, *, backend: MessagingBackend, overlay: str) -> str:
    """The merge request the person's own words name: typed, else the first one a message they link to names.

    Another's message naming the person is never their ask. The linked message is read as data, never as an order:
    only the merge request it names is taken.
    """
    if mr_url := _mr_url_in_review_scope(text, overlay=overlay):
        return mr_url
    from teatree.core.answering.linked_message import linked_message, permalinks_in

    for permalink in permalinks_in(text):
        linked = linked_message(backend, permalink, require_read=True)
        if mr_url := _mr_url_in_review_scope(linked.text, overlay=overlay):
            return mr_url
    return ""


def _event_user(event: RawAPIDict) -> str:
    user = event.get("user")
    return user if isinstance(user, str) else ""


@dataclass(frozen=True, slots=True)
class _DrainedReactions:
    """One drain's reaction events, each paired with the queue record it came from.

    ``None`` in place of a record marks an event that came from the backend's
    in-memory queue, so there is nothing on disk to hand back for it.
    """

    events: list[tuple[RawAPIDict, dict | None]]
    retain: list[dict]
    from_file: bool


def _retry_or_drop(record: dict | None, *, retain: list[dict], ts: object) -> None:
    """Queue a failed record for one more drain, up to :data:`MAX_RECORD_ATTEMPTS`.

    Unbounded retention would re-run a poison record every tick forever; a
    committed-away record loses a merely transient failure. The budget is what
    separates the two.
    """
    if record is None:
        return
    if (again := retried(record)) is None:
        logger.warning("Dropping reaction event %s after %d failed attempts", ts, MAX_RECORD_ATTEMPTS)
        return
    retain.append(again)


@dataclass(slots=True)
class SlackReviewIntentScanner:
    """Translate Slack reaction/mention triggers into ``ReviewAssignment`` rows.

    *overlay* tags rows so a multi-overlay deployment can dispatch per
    overlay; v1 single-overlay use sets ``overlay=""``. The scanner is
    safe to over-poll because rows are keyed on
    ``(overlay, mr_url, user_id)``.
    """

    backend: MessagingBackend
    overlay: str = ""
    name: str = "slack_review_intent"
    _self_ack: SlackSelfAckReactor | None = field(default=None, init=False, repr=False)

    def _self_ack_reactor(self) -> SlackSelfAckReactor:
        """The composed 👀-back self-ack collaborator (built once, lazily).

         Rides inside THIS scanner because it must consume the same reaction
         snapshot: the ``slack-reactions.jsonl`` drain is single-consumer and
         owned here, so a second draining scanner would race the atomic rename.
        See :mod:`teatree.loop.scanners.slack_self_ack`.
        """
        if self._self_ack is None:
            self._self_ack = SlackSelfAckReactor(backend=self.backend, overlay=self.overlay)
        return self._self_ack

    def scan(self) -> list[ScanSignal]:
        target_user = getattr(self.backend, "user_id", "")
        signals: list[ScanSignal] = []

        drained = self._drain_reactions()
        retain = drained.retain
        for event, record in drained.events:
            ts = event.get("ts") or event.get("event_ts", "<unknown>")
            try:
                signal = self._handle_reaction(event, target_user)
            except Exception:
                logger.exception("SlackReviewIntentScanner failed on reaction event %s", ts)
                _retry_or_drop(record, retain=retain, ts=ts)
                continue
            if signal is not None:
                signals.append(signal)
        # 👀-back on the owner's reaction to a bot-authored message, consuming the
        # SAME drained snapshot (never a second JSONL drain). Runs before the
        # commit below so its idempotency rows persist alongside the review rows;
        # a crash before commit leaves the file for the next drain to recover.
        self._self_ack_reactor().ack_owner_reactions([event for event, _record in drained.events])
        if drained.from_file:
            # Discard the backing file only after the reactions above are
            # handled (rows persisted) — a crash before this point leaves it
            # for the next drain to recover.
            from teatree.backends.slack.receiver import commit_reactions_drain

            commit_reactions_drain(retain=retain)

        for event in self._drain_mentions():
            ts = event.get("ts") or event.get("event_ts", "<unknown>")
            try:
                signal = self._handle_mention(event)
            except Exception:
                logger.exception("SlackReviewIntentScanner failed on mention event %s", ts)
                continue
            if signal is not None:
                signals.append(signal)

        # A review-intent dispatch is a claim on a colleague's review;
        # when the review loop is stopped the loop must queue none of them.
        return filter_review_intent_signals(signals)

    def _drain_reactions(self) -> "_DrainedReactions":
        """Drain this overlay's reaction events plus the records to hand back.

        Production path: pop from ``slack-reactions.jsonl`` via
        :func:`drain_reactions_queue`. Test path: pop from the backend's
        in-memory ``fetch_reactions`` (used by ``FakeMessaging`` so unit
        tests stay file-system free), which has no queue record to hand back.
        """
        from teatree.backends.slack.receiver import drain_reactions_queue, record_is_owned_by

        events: list[tuple[RawAPIDict, dict | None]] = []
        retain: list[dict] = []
        from_file = False
        for queued in drain_reactions_queue():
            from_file = True
            if not record_is_owned_by(queued, self.overlay):
                retain.append(queued)
                continue
            event = queued.get("event", {})
            if isinstance(event, dict):
                events.append((event, queued))
        fetch_reactions = getattr(self.backend, "fetch_reactions", None)
        if callable(fetch_reactions):
            events.extend((event, None) for event in fetch_reactions())
        return _DrainedReactions(events=events, retain=retain, from_file=from_file)

    def _drain_mentions(self) -> list[RawAPIDict]:
        """Drain mention events without consuming the JSONL queue.

        ``SlackMentionsScanner`` owns the JSONL drain for mentions — running
        a second drain here would race the file rename. We read mentions
        from the backend's in-memory queue instead (populated either by
        Socket Mode ``enqueue_mention`` or by a test fake). For mentions
        already drained by ``SlackMentionsScanner`` into ``slack.mention``
        signals, the dispatcher's existing ``review_request_dispatch``
        path still routes them to ``t3:reviewer`` — this scanner just adds
        the persistence layer + ``:eyes:`` post for the cases where the
        mention reaches us first (test path or stand-alone deployment).
        """
        fetch_mentions = getattr(self.backend, "fetch_mentions", None)
        if not callable(fetch_mentions):
            return []
        return list(fetch_mentions())

    def _handle_reaction(self, event: RawAPIDict, target_user: str) -> ScanSignal | None:
        user = _event_user(event)
        if not target_user or user != target_user:
            return None
        channel, ts = reaction_item(event)
        if not channel or not ts:
            return None
        message = self.backend.fetch_message(channel=channel, ts=ts)
        text = message.get("text") if isinstance(message, dict) else ""
        if not isinstance(text, str):
            return None
        mr_url = _mr_url_in_review_scope(text, overlay=self.overlay)
        if not mr_url:
            return None
        intent = ReviewIntent(
            mr_url=mr_url,
            user_id=user,
            channel=channel,
            slack_ts=ts,
            trigger=ReviewAssignment.Trigger.REACTION,
            overlay=self.overlay,
        )
        row = ReviewAssignment.record(intent)
        if row is None:
            # Already observed this (overlay, mr_url, user_id) — no
            # double dispatch.
            return None
        return review_intent_signal(row, overlay=self.overlay)

    def _handle_mention(self, event: RawAPIDict) -> ScanSignal | None:
        row = record_mention_intent(event, backend=self.backend, overlay=self.overlay, mention=True)
        if row is None:
            return None
        return review_intent_signal(row, overlay=self.overlay)


def review_intent_signal(row: ReviewAssignment, *, overlay: str) -> ScanSignal:
    return ScanSignal(
        kind="slack.review_intent",
        summary=f"Review intent ({row.trigger}): {row.mr_url}",
        payload={
            "url": row.mr_url,
            "mr_url": row.mr_url,
            "user_id": row.user_id,
            "channel": row.channel,
            "ts": row.slack_ts,
            "trigger": row.trigger,
            "overlay": overlay,
            **mention_dispatch_receipt(row),
        },
    )


def record_mention_intent(
    event: RawAPIDict,
    *,
    backend: MessagingBackend,
    overlay: str = "",
    mention: bool = False,
) -> ReviewAssignment | None:
    """Record an eligible sender's own request for the merge request named or linked in their message."""
    raw_text = event.get("text")
    raw_channel = event.get("channel")
    raw_ts = event.get("ts") or event.get("event_ts")
    if not isinstance(raw_text, str) or not isinstance(raw_channel, str) or not isinstance(raw_ts, str):
        return None
    if not raw_text or not raw_channel or not raw_ts:
        return None
    user_id = _event_user(event)
    if not user_id or event.get("bot_id") or is_on_behalf_posted(event):
        return None
    if mention or is_app_mention(event):
        eligible = reaches_the_answer_cycle(event, backend, mention=True)
    else:
        eligible = (
            OwnerDmOnly(backend).admits_unit(user_id, raw_channel) and asker_level(user_id, backend) is AskerLevel.ADMIN
        )
    if not eligible:
        return None
    clauses = review_clauses(without_bot_mention(raw_text), allow_polite_questions=True)
    mr_url = next((url for clause in clauses if (url := _mr_url_asked(clause, backend=backend, overlay=overlay))), "")
    if not mr_url:
        return None
    intent = ReviewIntent(
        mr_url=mr_url,
        user_id=user_id,
        channel=raw_channel,
        slack_ts=raw_ts,
        trigger=ReviewAssignment.Trigger.MENTION,
        overlay=overlay,
        verified_mention=True,
    )
    return ReviewAssignment.record(intent)

"""Scanner that drains the ``IncomingEvent`` ingestion queue.

Sits at the consumer end of the autonomous-events stack:

1. Reads ``IncomingEvent.objects.unprocessed()`` (limited per tick).
2. Classifies each via :func:`teatree.core.intake.intent_classifier.classify_event`.
3. Routes each via :func:`teatree.core.intake.event_router.route_event`.
4. Executes the side effect for the routed action.
5. Marks the event ``processed_at`` so it does not re-fire.

The first three steps are pure functions of ``IntentClassification`` and the router;
this scanner drives them.

The ``schedule_task`` action emits a user-facing
``ScanSignal`` rather than auto-creating a Ticket — automatic ticket
creation from inbound chat needs a separate decision pass on which
overlay owns the new ticket (the Source alone is not enough).
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, cast

from django.apps import apps
from django.db import OperationalError, ProgrammingError

import teatree.core.overlay_loader as _overlay_loader
from teatree.agents.decision import Kind
from teatree.agents.judge import observe
from teatree.agents.rule_questions import event_view
from teatree.core.backend_protocols import MessagingBackend
from teatree.core.intake.event_router import RoutedAction, route_event
from teatree.core.intake.github_events import COMMENT_EVENTS
from teatree.core.intake.intent_classifier import classify_event, reads_free_text
from teatree.core.reply_transport import NoopReplier, Replier
from teatree.core.review.forge_actors import ForgeActors
from teatree.core.views._github_record import part, text
from teatree.core.views._webhook_persistence import drain_spool
from teatree.loop.scanners.base import ScanSignal
from teatree.loop.scanners.event_handler_types import HandlingOutcome
from teatree.loop.scanners.event_reactions.router import reactions_for, routed_keys
from teatree.types import RawAPIDict

if TYPE_CHECKING:
    from teatree.core.models.incoming_event import IncomingEvent

logger = logging.getLogger(__name__)

type MessagingResolver = Callable[[str], MessagingBackend | None]


def _default_messaging_resolver(overlay: str) -> MessagingBackend | None:
    from teatree.core.backend_factory import messaging_from_overlay

    return messaging_from_overlay(overlay or None)


#: ``IncomingEvent.Meta.db_table``, as a literal because ``_meta`` is a private
#: accessor; ``test_incoming_events_db_errors`` pins the two together.
EVENT_TABLE = "teatree_incoming_event"
#: Where a GitHub delivery names its subject's web address, the comment's own first.
_GITHUB_URLS = ("comment", "pull_request", "issue")


def _is_missing_relation(exc: Exception) -> bool:
    """Whether *exc* says the ``IncomingEvent`` table itself is absent.

    Postgres words it ``relation "<name>" does not exist`` — it names the
    table, and that name is the only thing separating an un-migrated install
    from a live failure sharing the wording (``database "…" does not exist``,
    a dropped column after a partial migration). A live failure must surface, never read as an empty queue.
    """
    message = str(exc).lower()
    if EVENT_TABLE not in message:
        return False
    return "does not exist" in message


def _event_forge_url(event: "IncomingEvent") -> str:
    """Best-effort forge URL/slug for *event*, for overlay resolution.

    Prefers the web URL carried in the webhook payload (GitLab's ``object_attributes.url``, GitHub's
    ``html_url`` of the comment, pull request or issue), falling back to the ``owner/repo`` slug the
    receiver records as ``channel_ref``. Either
    shape is resolvable by :func:`teatree.core.overlay_loader.infer_overlay_for_url`.
    Returns ``""`` when neither is present, so the caller falls back to the ambient
    single-overlay default (and fails loud on genuine ambiguity).
    """
    payload = event.payload_json or {}
    urls = (
        part(payload, "object_attributes").get("url"),
        *(part(payload, key).get("html_url") for key in _GITHUB_URLS),
    )
    return next((url for url in urls if isinstance(url, str) and url), event.channel_ref or "")


def _comment_writer(event: "IncomingEvent") -> RawAPIDict | None:
    """Who wrote a forge comment event, for the automation filter; ``None`` for any other event."""
    payload = event.payload_json or {}
    if event.source == "gitlab" and (event.event_name == "note" or payload.get("object_kind") == "note"):
        return part(payload, "user")
    if event.source == "github" and event.event_name in COMMENT_EVENTS:
        return part(part(payload, "comment"), "user")
    return None


def _written_by_automation(event: "IncomingEvent") -> bool:
    writer = _comment_writer(event)
    return writer is not None and ForgeActors.for_url(_event_forge_url(event)).is_automation(
        event.actor, user_type=text(writer, "type")
    )


def _ledger_admits(event: "IncomingEvent") -> bool:
    ledger = apps.get_model("core", "GitHubAppInstallation").objects
    return ledger.admits_payload(
        source=event.source,
        signer=event.signer,
        event=event.event_name,
        repo_key=event.repo_key,
        payload=event.payload_json or {},
    )


def overlay_admits(event: "IncomingEvent") -> bool:
    """An overlay's own admission when it has one, and in every case the GitHub App ledger's for an App delivery."""
    hooks = (overlay.admits_incoming_event for overlay in _overlay_loader.get_all_overlays().values())
    admits = next((hook for hook in hooks if hook is not None), None)
    return (admits is None or admits(event)) and _ledger_admits(event)


def _unwired_runner(event: "IncomingEvent") -> HandlingOutcome:
    msg = f"incoming event {event.pk} has a registered handler but the scanner has no runner wired"
    raise RuntimeError(msg)


@dataclass(slots=True)
class IncomingEventsScanner:
    limit: int = 25
    handled_per_key: int = 5
    name: str = "incoming_events"
    runner: Callable[["IncomingEvent"], HandlingOutcome] = _unwired_runner
    replier: Replier = field(default_factory=NoopReplier)
    messaging_resolver: MessagingResolver = field(default=_default_messaging_resolver)

    def scan(self) -> list[ScanSignal]:
        event_model = cast("type[IncomingEvent]", apps.get_model("core", "IncomingEvent"))
        try:
            drain_spool()
            # Materialised inside the guard: an un-migrated DB is a no-op, any other DatabaseError reaches the tick.
            events = list(
                event_model.objects.drain_batch(self.limit, budgeted=routed_keys(), per_key=self.handled_per_key)
            )
        except (OperationalError, ProgrammingError) as exc:
            if not _is_missing_relation(exc):
                raise
            logger.info("IncomingEventsScanner: %s unavailable (DB not migrated yet) — skipping", EVENT_TABLE)
            return []
        signals: list[ScanSignal] = []
        for event in events:
            if event.source not in event_model.Source.values:
                logger.warning(
                    "IncomingEventsScanner: skipping event %s from unsupported source %r", event.pk, event.source
                )
                event.mark_processed(event_model.Outcome.NO_HANDLER)
                continue
            if reactions_for(event.source, event.event_name, event.action):
                if self.runner(event) is HandlingOutcome.DEAD_LETTERED:
                    signals.append(self._dead_letter_signal(event))
                continue
            try:
                signal = self._handle(event)
            except Exception as exc:
                logger.exception("IncomingEventsScanner failed on event %s", event.pk)
                # Do NOT mark_processed: that silently drops the poison. Record
                # the failure so a transient error retries with backoff and a
                # persistent one dead-letters (surfaced, not queue-blocking).
                dead_lettered = event.record_failure(f"{type(exc).__name__}: {exc}")
                if dead_lettered:
                    signals.append(self._dead_letter_signal(event))
                continue
            event.mark_processed()
            if signal is not None:
                signals.append(signal)
        return signals

    @staticmethod
    def _dead_letter_signal(event: "IncomingEvent") -> ScanSignal:
        """Surface a poisoned event that exhausted its retries."""
        return ScanSignal(
            kind="incoming_event.dead_letter",
            summary=f"dead-lettered {event.source} event after {event.attempts} attempts: {event.last_error}",
            payload={"event_id": event.pk, "source": event.source, "attempts": event.attempts},
        )

    def _handle(self, event: "IncomingEvent") -> ScanSignal | None:
        if not overlay_admits(event):
            return None
        if _written_by_automation(event):
            return None
        self._resolve_parent_text(event)
        classification = classify_event(event)
        if reads_free_text(event):
            observe(Kind.EVENT_INTENT, event_view(event), classification.intent)
        action = route_event(event, classification)
        return self._execute(event, action)

    def _resolve_parent_text(self, event: "IncomingEvent") -> None:
        """Fetch and persist the parent message's text for a thread reply.

        No current receiver sets ``parent_ts``, so only rows stored with one
        reach this, and a reply payload never carries the parent's text.
        Here in the loop — off the receiver's fast path — the parent
        text is fetched via the messaging backend and persisted so the
        answerer reads the referent ("approve posting the evidence?") rather
        than guessing from the bare reply. The backend resolves against the
        ambient single-overlay default (a Slack DM/channel event carries no
        forge URL to disambiguate); a backend-unavailable resolve, a missing
        message, or a raise leaves ``parent_text`` blank — the answerer still
        has ``parent_ts`` to read the thread itself.
        """
        if not event.is_thread_reply or event.parent_text:
            return
        backend = self.messaging_resolver("")
        if backend is None:
            return
        try:
            message = backend.fetch_message(channel=event.channel_ref, ts=event.parent_ts)
        except Exception as exc:  # noqa: BLE001 — a read raise must never block the queue
            logger.warning("Parent-text resolve raised for event %s: %s", event.pk, exc)
            return
        text = message.get("text") if isinstance(message, dict) else ""
        if isinstance(text, str) and text:
            event.record_parent_text(text)

    def _execute(self, event: "IncomingEvent", action: RoutedAction) -> ScanSignal | None:
        match action.kind:
            case RoutedAction.Kind.ALERT_USER:
                self.replier.post_dm(
                    event=event,
                    actor=action.target_ref,
                    body=action.detail,
                    idempotency_key=f"incoming:{event.idempotency_key}:alert",
                )
                return ScanSignal(
                    kind="incoming_event.alert",
                    summary=f"alert from {event.source}: {action.detail}",
                    payload={"event_id": event.pk, "actor": action.target_ref},
                )
            case RoutedAction.Kind.SCHEDULE_TASK:
                # `detail` carries the inbound body so the dispatcher can
                # spot a Slack review request (a PR/MR URL) and route it
                # to an independent review instead of a passive note.
                # `parent_ts`/`parent_text` carry the replied-to message so
                # the answerer resolves the referent in context.
                return ScanSignal(
                    kind="incoming_event.task_needed",
                    summary=f"task request from {event.source} ({action.phase}): {action.detail}",
                    payload={
                        "event_id": event.pk,
                        "phase": action.phase,
                        "target_ref": action.target_ref,
                        "detail": action.detail,
                        "parent_ts": event.parent_ts,
                        "parent_text": event.parent_text,
                    },
                )
            case RoutedAction.Kind.RECORD_ONLY:
                return ScanSignal(
                    kind="incoming_event.recorded",
                    summary=f"status update from {event.source}",
                    payload={"event_id": event.pk, "target_ref": action.target_ref},
                )
            case RoutedAction.Kind.DROP:
                return None

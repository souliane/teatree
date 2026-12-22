from datetime import datetime, timedelta
from typing import ClassVar

from django.db import models
from django.utils import timezone

from teatree.core.managers import IncomingEventManager
from teatree.core.models.provenance import Provenance

#: Attempts a poisoned event gets before it is dead-lettered. Each
#: failed drain records the error and schedules an exponential-backoff retry;
#: past this many attempts the event stops re-firing and surfaces for triage
#: instead of blocking the queue forever.
MAX_INGEST_ATTEMPTS = 5

#: Backoff base — the delay before the first retry doubles each attempt,
#: capped so a persistently-failing event never schedules its retry beyond
#: a bounded horizon.
_RETRY_BASE = timedelta(seconds=30)
_RETRY_CAP = timedelta(hours=1)

#: How far each origin's word is taken: a poll guesses from a listing, a forge's own delivery says what happened.
_ORIGIN_TRUST = {"poll": 0, "relay": 1, "webhook": 1}


class IncomingEvent(models.Model):
    """Ledger row and retry outbox for an inbound event.

    A worker holds the delivery until its handling deadline. The wake and drain
    resume from saved reactions, and only the current claim may settle the row.
    """

    class Source(models.TextChoices):
        SLACK = "slack", "Slack"
        GITLAB = "gitlab", "GitLab"
        GITHUB = "github", "GitHub"
        NOTION = "notion", "Notion"
        CI = "ci", "CI"

    class Origin(models.TextChoices):
        WEBHOOK = "webhook", "Webhook"
        RELAY = "relay", "Relay"
        POLL = "poll", "Poll"

    class Outcome(models.TextChoices):
        HANDLED = "handled", "Handled"
        NO_HANDLER = "no_handler", "No handler"
        SUPERSEDED = "superseded", "Superseded"
        NOT_ADMITTED = "not_admitted", "Not admitted"
        REPLAYED = "replayed", "Replayed"

    source = models.CharField(max_length=16, choices=Source.choices)
    event_name = models.CharField(max_length=64, blank=True)
    signer = models.CharField(max_length=64, blank=True)
    origin = models.CharField(max_length=16, choices=Origin.choices, blank=True)
    repo_key = models.CharField(max_length=64, blank=True)
    action = models.CharField(max_length=64, blank=True)
    occurred_at = models.DateTimeField(null=True, blank=True)
    occurred_at_unknown = models.BooleanField(default=False)
    actor = models.CharField(max_length=255, blank=True)
    channel_ref = models.CharField(max_length=255, blank=True)
    thread_ref = models.CharField(max_length=255, blank=True)
    parent_ts = models.CharField(max_length=255, blank=True)
    parent_text = models.TextField(blank=True)
    body = models.TextField(blank=True)
    payload_json = models.JSONField(default=dict, blank=True)
    # Context firewall: the trust origin of this inbound content, stamped once at
    # the persist chokepoint (``classify_provenance``). Fail-closed default ``public``
    # (most untrusted) so an unstamped row is never read as trusted.
    provenance = models.CharField(max_length=32, default=Provenance.PUBLIC.value)
    received_at = models.DateTimeField(default=timezone.now)
    processed_at = models.DateTimeField(null=True, blank=True)
    idempotency_key = models.CharField(max_length=255, unique=True)
    attempts = models.PositiveIntegerField(default=0)
    last_error = models.TextField(blank=True)
    next_retry_at = models.DateTimeField(null=True, blank=True)
    dead_lettered_at = models.DateTimeField(null=True, blank=True)
    outcome = models.CharField(max_length=16, choices=Outcome.choices, blank=True)
    reacted = models.JSONField(default=list, blank=True)

    objects = IncomingEventManager()

    class Meta:
        db_table = "teatree_incoming_event"
        ordering: ClassVar = ["-received_at"]
        indexes: ClassVar = [
            models.Index(fields=["source", "received_at"]),
            models.Index(fields=["source", "repo_key", "event_name", "origin", "received_at"]),
            models.Index(fields=["processed_at"]),
            models.Index(fields=["dead_lettered_at"]),
        ]

    def __str__(self) -> str:
        return f"{self.source}:{self.idempotency_key}"

    @staticmethod
    def origins_below(origin: str) -> list[str]:
        """The origins whose row a record of *origin* takes over when both report one change; an unknown one, none."""
        trust = _ORIGIN_TRUST.get(origin, 0)
        return [other for other, rank in _ORIGIN_TRUST.items() if rank < trust]

    @property
    def is_thread_reply(self) -> bool:
        """True iff this event is a reply under a parent message."""
        return bool(self.parent_ts)

    def mark_processed(self, outcome: str = "") -> None:
        self.processed_at = timezone.now()
        update_fields = ["processed_at"]
        if outcome:
            self.outcome = outcome
            update_fields.append("outcome")
        if type(self).objects.is_settled_forge(self.source, dead_lettered=self.dead_lettered_at is not None):
            self.body = ""
            self.payload_json = {}
            self.last_error = ""
            update_fields.extend(["body", "payload_json", "last_error"])
        self.save(update_fields=update_fields)

    def record_reaction(self, name: str) -> None:
        self.reacted = [*self.reacted, name]
        self.save(update_fields=["reacted"])

    def record_failure(
        self,
        error: str,
        *,
        max_attempts: int = MAX_INGEST_ATTEMPTS,
        now: datetime | None = None,
    ) -> bool:
        """Record a failed drain attempt; return True iff this dead-letters the event.

        A drain that raises must never silently drop the event (``mark_processed``
        would hide the poison) nor block the queue (an unbounded re-fire loop
        starves every following event). Instead each failure bumps ``attempts``,
        stores the truncated ``error``, and either schedules an
        exponential-backoff retry (``next_retry_at``) or — once ``attempts``
        reaches ``max_attempts`` — dead-letters the event (``dead_lettered_at``)
        so it stops re-firing and surfaces for triage. The event is left
        ``processed_at is None`` on a retry so the next due tick re-drains it;
        dead-lettering does not set ``processed_at`` either, because the
        ``unprocessed`` query excludes dead-lettered rows on its own.
        """
        moment = now or timezone.now()
        self.attempts += 1
        self.last_error = error[:2000]
        if self.attempts >= max_attempts:
            self.dead_lettered_at = moment
            self.next_retry_at = None
            self.save(update_fields=["attempts", "last_error", "dead_lettered_at", "next_retry_at"])
            return True
        self.next_retry_at = moment + self._backoff(self.attempts)
        self.save(update_fields=["attempts", "last_error", "next_retry_at"])
        return False

    def rearm(self) -> None:
        """Hand the row back to the drain with a fresh retry budget; the reactions it went through stay recorded."""
        self.attempts = 0
        self.dead_lettered_at = None
        self.next_retry_at = None
        self.save(update_fields=["attempts", "dead_lettered_at", "next_retry_at"])

    @staticmethod
    def _backoff(attempts: int) -> timedelta:
        """Exponential backoff for retry *attempts*, capped at ``_RETRY_CAP``."""
        delay = _RETRY_BASE * (2 ** (attempts - 1))
        return min(delay, _RETRY_CAP)

    def record_parent_text(self, text: str) -> None:
        """Persist the resolved parent-message *text* (single-field write)."""
        self.parent_text = text
        self.save(update_fields=["parent_text"])

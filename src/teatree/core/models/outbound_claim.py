"""Claim ledger for outbound posts made by the agent.

Every time the agent (or one of the CLI surfaces it drives) publishes
something to a third-party system on the user's behalf — a Slack DM, a
GitLab note, a GitLab approval, a Notion comment/edit — we record one
``OutboundClaim`` row in the same transaction as the publish-success
path. The drift verifier scanner (``loop.scanners.outbound_audit``)
later picks up each claim and confirms the artifact actually exists in
the third-party system; if not, the claim is flipped to
``drift_detected=True`` and the user is DM'd by the overlay bot.

Why this matters: "I said I posted X" is one of the easiest agent
failure modes to hide. Transport returns 200, log says "OK posted", but
the actual API state never received the call (race, retry collapse,
phantom success). A claim ledger + verifier is the cheapest "did the
thing I claimed actually happen?" gate.

Out of scope of ``BotPing``: ``BotPing`` audits *notify_user*'s
own happy/sad path so the helper itself is idempotent. ``OutboundClaim``
covers every outbound surface uniformly so the drift verifier has one
table to scan, not N.
"""

import datetime as dt
from typing import ClassVar

from django.db import models, transaction
from django.utils import timezone


class OutboundClaimManager(models.Manager["OutboundClaim"]):
    def reaction_recorded(self, *, channel: str, ts: str, emoji: str) -> bool:
        """The factory placed *emoji* there and has not taken it back, or settled that it will not send it."""
        key = OutboundClaim.reaction_key(channel, ts, emoji)
        return self.filter(idempotency_key=key, undone_at__isnull=True).exists()

    def reaction_held_by_the_gate(self, *, channel: str, ts: str, emoji: str) -> bool:
        """Whether *emoji* there stands unsent only because the on-behalf gate held it."""
        key = OutboundClaim.reaction_key(channel, ts, emoji)
        return self.filter(
            idempotency_key=key, undone_at__isnull=True, **{f"extra__{OutboundClaim.GATE_HOLD}": True}
        ).exists()

    def reaction_placed(self, *, channel: str, ts: str, emoji: str) -> bool:
        return self.reaction_placed_at(channel=channel, ts=ts, emoji=emoji) is not None

    def reaction_placed_at(self, *, channel: str, ts: str, emoji: str) -> dt.datetime | None:
        key = OutboundClaim.reaction_key(channel, ts, emoji)
        placed = self.filter(idempotency_key=key, undone_at__isnull=True, drift_detected=False)
        return placed.values_list("claim_ts", flat=True).first()

    def record_reaction(self, *, channel: str, ts: str, emoji: str, target_url: str = "") -> None:
        """Record a placed reaction; one put back after its undo is live again on the same row."""
        self._settle_reaction(OutboundClaim.reaction_key(channel, ts, emoji), target_url=target_url, unplaced="")

    def record_reaction_unplaced(self, *, channel: str, ts: str, emoji: str, reason: str, target_url: str = "") -> None:
        """Record a reaction the factory will not send: refused for good, or already said by the person it acts as."""
        self._settle_reaction(OutboundClaim.reaction_key(channel, ts, emoji), target_url=target_url, unplaced=reason)

    def record_reaction_held(self, *, channel: str, ts: str, emoji: str, reason: str, target_url: str = "") -> None:
        """Record a reaction the on-behalf gate held: unsent until the gate would let it out."""
        key = OutboundClaim.reaction_key(channel, ts, emoji)
        self._settle_reaction(key, target_url=target_url, unplaced=reason, held_by_gate=True)

    def _settle_reaction(self, key: str, *, target_url: str, unplaced: str, held_by_gate: bool = False) -> None:
        now = timezone.now()
        settled = {
            "claim_ts": now,
            "drift_detected": bool(unplaced),
            "drift_reason": unplaced,
            "drift_alerted_at": now if unplaced else None,
        }
        with transaction.atomic():
            row, _ = self.update_or_create(
                idempotency_key=key,
                defaults={"undone_at": None, "undone_by": "", **settled},
                create_defaults={"kind": OutboundClaim.Kind.SLACK_REACTION.value, "target_url": target_url, **settled},
            )
            extra = {name: value for name, value in (row.extra or {}).items() if name != OutboundClaim.GATE_HOLD}
            if held_by_gate:
                extra[OutboundClaim.GATE_HOLD] = True
            if extra != (row.extra or {}):
                row.extra = extra
                row.save(update_fields=["extra"])

    def mark_reaction_undone(self, *, channel: str, ts: str, emoji: str, by: str) -> None:
        key = OutboundClaim.reaction_key(channel, ts, emoji)
        self.filter(idempotency_key=key, undone_at__isnull=True).update(undone_at=timezone.now(), undone_by=by)


class OutboundClaim(models.Model):
    """One outbound artifact the agent claims to have published.

    The verifier sets ``verified_at`` once a third-party GET confirms the
    artifact exists, or sets ``drift_detected=True`` + ``drift_reason``
    + ``drift_alerted_at`` once it has DM'd the user about the drift.
    Dedupe on ``drift_alerted_at`` keeps the same drift from re-firing
    every tick — see :class:`OutboundAuditScanner`.
    """

    #: The ``extra`` key marking a reaction the on-behalf gate held: asked again only once the gate would pass it.
    GATE_HOLD: ClassVar[str] = "gate_hold"

    class Kind(models.TextChoices):
        SLACK_DM = "slack_dm", "Slack DM"
        SLACK_REACTION = "slack_reaction", "Slack reaction"
        GITLAB_NOTE = "gitlab_note", "GitLab note"
        GITLAB_APPROVE = "gitlab_approve", "GitLab approve"
        NOTION_COMMENT = "notion_comment", "Notion comment"
        NOTION_EDIT = "notion_edit", "Notion edit"

    agent_session_id = models.CharField(max_length=255, blank=True)
    kind = models.CharField(max_length=32, choices=Kind.choices)
    target_url = models.URLField(max_length=1024, blank=True)
    idempotency_key = models.CharField(max_length=255, unique=True)
    claim_ts = models.DateTimeField(default=timezone.now)
    verified_at = models.DateTimeField(null=True, blank=True)
    drift_detected = models.BooleanField(default=False)
    drift_reason = models.TextField(blank=True)
    drift_alerted_at = models.DateTimeField(null=True, blank=True)
    extra = models.JSONField(default=dict, blank=True)
    #: The factory took the artifact back; the row stays as the record of both the action and its undo.
    undone_at = models.DateTimeField(null=True, blank=True)
    undone_by = models.CharField(max_length=128, blank=True)

    objects: ClassVar[OutboundClaimManager] = OutboundClaimManager()

    class Meta:
        db_table = "teatree_outbound_claim"
        ordering: ClassVar = ["-claim_ts"]
        indexes: ClassVar = [
            models.Index(fields=["kind", "claim_ts"]),
            models.Index(fields=["verified_at", "drift_detected"]),
            models.Index(fields=["drift_detected", "drift_alerted_at"]),
        ]

    def __str__(self) -> str:
        status = "verified" if self.verified_at is not None else "drift" if self.drift_detected else "pending"
        return f"OutboundClaim[{self.kind}/{status}] {self.idempotency_key}"

    @staticmethod
    def reaction_key(channel: str, ts: str, emoji: str) -> str:
        return f"slack_reaction:{channel}:{ts}:{emoji}"

    def mark_verified(self) -> None:
        """Close a claim the publisher itself proved by re-reading the artifact after the write."""
        self.verified_at = timezone.now()
        self.save(update_fields=["verified_at"])

    def record_drift(self, reason: str) -> None:
        """Close a claim whose publisher saw its own write not land and already told the operator so."""
        self.drift_detected = True
        self.drift_reason = reason
        self.drift_alerted_at = timezone.now()
        self.save(update_fields=["drift_detected", "drift_reason", "drift_alerted_at"])

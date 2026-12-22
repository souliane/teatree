"""Per-send provenance/delegation audit for the outbound send-proxy (M-C).

Every outbound artifact that routes through :mod:`teatree.core.send_proxy`
writes one ``SendAudit`` row: the destination it went to, the allowlist verdict
the proxy computed, whether redaction fired, and — the part the approval dial consumes — the
delegation provenance (which directive / ticket / human authorized the send).

Sibling of :class:`~teatree.core.models.on_behalf_approval.OnBehalfAudit`
(who approved a colleague post) and
:class:`~teatree.core.models.outbound_claim.OutboundClaim` (did the post I
claimed actually land): ``OnBehalfAudit`` audits the *approval*, ``OutboundClaim``
audits *delivery drift*, and ``SendAudit`` audits the *policy decision* at the one
outbound chokepoint.

Issue-create judgments also live here with an ``_judgment`` action, ``other``
channel, private destination and full payload summary; ``warned`` marks the
absence of a send-policy decision.

The row is best-effort — a failed audit write never blocks or rolls back the send
(the proxy swallows the DB error) — so it can lag the wire call but never breaks it.
"""

from collections.abc import Iterable
from typing import ClassVar, override

from django.db import models
from django.utils import timezone

from teatree.core.models.operator_identity import current_identity


class SendAudit(models.Model):
    """One outbound send or private issue judgment — its destination, verdict, and delegation.

    ``allowlist_verdict`` records the allowlist decision: a non-allowlisted
    destination is :attr:`Verdict.DENIED`; an allowlisted destination or the
    operator's own DM is :attr:`Verdict.ALLOWED`, and :attr:`Verdict.REFUSED` once the
    destination refused that write for good. Historical rows may carry
    :attr:`Verdict.WARNED` from before enforcement became unconditional or from
    private judgments that have no outbound allowlist decision.
    """

    class Channel(models.TextChoices):
        SLACK = "slack", "Slack"
        GITHUB = "github", "GitHub"
        GITLAB = "gitlab", "GitLab"
        OTHER = "other", "Other"

    class Verdict(models.TextChoices):
        ALLOWED = "allowed", "Allowed"
        WARNED = "warned", "Warned (audit-only, not blocked)"
        DENIED = "denied", "Denied (enforce-mode block)"
        REFUSED = "refused", "Refused where it was sent (not sent again)"

    channel = models.CharField(max_length=16, choices=Channel.choices)
    destination = models.CharField(max_length=512, blank=True)
    action = models.CharField(max_length=64, blank=True)
    target = models.CharField(max_length=512, blank=True)
    overlay = models.CharField(max_length=255, blank=True)
    allowlist_verdict = models.CharField(max_length=16, choices=Verdict.choices)
    redaction_applied = models.BooleanField(default=False)
    redaction_matches = models.JSONField(default=list, blank=True)
    #: Delegation provenance the per-action-class dial reads: the trust
    #: origin of the content (a ``Provenance`` value) plus the free-form
    #: ``authorized_by`` ref (``directive:<id>`` / ``ticket:<id>`` / a human id)
    #: naming which authority sanctioned this send.
    provenance = models.CharField(max_length=32, blank=True)
    authorized_by = models.CharField(max_length=255, blank=True)
    agent_session_id = models.CharField(max_length=255, blank=True)
    payload_summary = models.TextField(blank=True)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = "teatree_send_audit"
        ordering: ClassVar = ["-created_at"]
        indexes: ClassVar = [
            models.Index(fields=["channel", "destination"]),
            models.Index(fields=["overlay", "created_at"]),
        ]

    def __str__(self) -> str:
        return f"send-audit<{self.channel}:{self.destination} {self.allowlist_verdict}>"

    @override
    def save(
        self,
        force_insert: bool = False,
        force_update: bool = False,
        using: str | None = None,
        update_fields: Iterable[str] | None = None,
    ) -> None:
        self.authorized_by = self.authorized_by or current_identity()
        super().save(force_insert=force_insert, force_update=force_update, using=using, update_fields=update_fields)

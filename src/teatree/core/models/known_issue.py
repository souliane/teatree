"""Durable operational-health issue registry.

A :class:`KnownIssue` row is the compaction-surviving record of one thing the
global-health aggregator considers wrong right now — a stale loop tick, a
scanner failing repeatedly, an overlay-declared problem. Rows are AUTO-derived
each health computation from the deterministic signals
(:mod:`teatree.core.factory.operational_health`) and reconciled against the live signal
set: a signal that clears auto-resolves its row by construction, so an operator
never chases a stale entry — but only when every signal source ANSWERED, because a
source that could not be read reports the same absence as one reporting all-clear
(the ``complete`` argument to :meth:`KnownIssueManager.reconcile`). Rows are also manually addable (an operator records
something the deterministic signals cannot see) and manually dismissable (an
operator acknowledges an auto-derived issue they choose to live with).

The dedupe key is ``fingerprint`` — one stable string per distinct problem. An
auto signal re-appearing on the next tick updates the existing row's
``last_seen`` rather than creating a duplicate; that same fingerprint is what a
persistent-issue ticket-filing path would dedupe against.

Severity is the input to the chip color: ``critical`` drives red on its own,
``error`` and ``warning`` drive yellow (and red when three or more pile up), and
``info`` leaves the verdict alone. The thresholds live in
:mod:`teatree.core.factory.operational_health`, this model only
carries the per-issue severity.
"""

import logging
from datetime import timedelta
from typing import TYPE_CHECKING, ClassVar

from django.db import models, transaction
from django.utils import timezone

from teatree.core.factory.report import SUMMARY_CHARS
from teatree.core.factory.report import Severity as FindingSeverity

if TYPE_CHECKING:
    from teatree.core.factory.health_signal import HealthSignal

logger = logging.getLogger(__name__)


#: The kind of issue an agent must not be able to silence: the owner-channel disagreement clears itself when resolved.
UNDISMISSABLE_KIND = "gate_tamper"
OWN_MERGE_WAIT = "own_merge_wait"
LONG_MERGE_WAIT = timedelta(hours=48)


def merge_refusal_fingerprint(ticket_pk: int) -> str:
    """The one issue the board keeps open while it cannot confirm a ticket's forge merge."""
    return f"board-merge-refused:{ticket_pk}"


class KnownIssueManager(models.Manager["KnownIssue"]):
    """Read + reconcile surface for the operational-health issue registry.

    Callers ask for the open set (``open()``), record a live signal
    (``record_signal``), reconcile the auto-derived rows against the current
    signal set (``reconcile``), or perform the two operator verbs
    (``add_manual`` / ``dismiss``). The manager owns the open predicate and the
    auto-resolve rule so no caller re-derives them.
    """

    def open(self) -> models.QuerySet["KnownIssue"]:
        cutoff = timezone.now() - LONG_MERGE_WAIT
        return self.unresolved().exclude(kind=OWN_MERGE_WAIT, first_seen__gt=cutoff)

    def unresolved(self) -> models.QuerySet["KnownIssue"]:
        return self.filter(resolved_at__isnull=True, dismissed_at__isnull=True)

    def record_signal(self, signal: "HealthSignal") -> "KnownIssue":
        """Upsert the auto-derived row for *signal*, keyed on its fingerprint.

        A first sighting creates the row; a repeat sighting refreshes
        ``last_seen``, ``severity``, ``summary`` and ``evidence_url`` (the
        signal is the source of truth for those) and re-opens a row that had
        auto-resolved since. A row an operator has dismissed stays dismissed —
        the sighting only refreshes ``last_seen`` so the reconcile pass still
        sees it as live and does not fight the dismissal.
        """
        row, _opened = self._record_signal(self.get_queryset(), signal)
        return row

    @staticmethod
    def _record_signal(
        rows: models.QuerySet["KnownIssue"], signal: "HealthSignal", *, preserve_critical: bool = False
    ) -> tuple["KnownIssue", bool]:
        now = timezone.now()
        summary = signal.summary[:SUMMARY_CHARS]
        row, created = rows.get_or_create(
            fingerprint=signal.fingerprint,
            defaults={
                "overlay": signal.overlay,
                "kind": signal.kind,
                "severity": signal.severity,
                "summary": summary,
                "evidence_url": signal.evidence_url,
                "source": KnownIssue.Source.AUTO,
                "first_seen": now,
                "last_seen": now,
            },
        )
        if created:
            return row, True
        if preserve_critical and row.severity == KnownIssue.Severity.CRITICAL and row.resolved_at is None:
            return row, False
        if (
            row.summary == summary
            and all(
                getattr(row, field) == getattr(signal, field)
                for field in ("severity", "evidence_url", "kind", "overlay")
            )
            and (row.resolved_at is None or row.dismissed_at is not None)
            and now - row.last_seen < timedelta(seconds=60)
        ):
            return row, False
        reopened = row.resolved_at is not None and row.dismissed_at is None
        row.severity = KnownIssue.Severity(signal.severity)
        row.summary = summary
        row.evidence_url = signal.evidence_url
        row.kind = signal.kind
        row.overlay = signal.overlay
        row.last_seen = now
        if row.dismissed_at is None:
            row.resolved_at = None
        row.save(
            update_fields=[
                "severity",
                "summary",
                "evidence_url",
                "kind",
                "overlay",
                "last_seen",
                "resolved_at",
            ],
        )
        return row, reopened

    def record_reactive(self, signal: "HealthSignal", *, preserve_critical: bool = False) -> "KnownIssue":
        with transaction.atomic():
            row, _opened = self._record_reactive(signal, preserve_critical=preserve_critical)
        return row

    def _record_reactive(self, signal: "HealthSignal", *, preserve_critical: bool = False) -> tuple["KnownIssue", bool]:
        locked = self.select_for_update()  # select-for-update: caller-atomic
        row, opened = self._record_signal(locked, signal, preserve_critical=preserve_critical)
        self.filter(pk=row.pk).update(auto_resolve=False)
        return row, opened

    def record_report(self, signal: "HealthSignal") -> tuple["KnownIssue", bool]:
        """Count the report and indicate whether it opens or reopens the finding."""
        with transaction.atomic():
            row, opened = self._record_reactive(signal)
            today = timezone.now().date()
            self.filter(pk=row.pk).update(
                day_count=models.Case(models.When(counted_on=today, then=models.F("day_count") + 1), default=1),
                counted_on=today,
            )
            row.refresh_from_db()
            counted = f" ({row.day_count} today)"
            row.summary = f"{signal.summary[: SUMMARY_CHARS - len(counted)]}{counted}"
            row.save(update_fields=["summary"])
        return row, opened

    def resolve_fingerprint(self, fingerprint: str) -> int:
        """Resolve the open row, reading first so a clear with nothing open sends no write."""
        still_open = self.filter(fingerprint=fingerprint, resolved_at__isnull=True)
        return still_open.update(resolved_at=timezone.now()) if still_open.exists() else 0

    def reconcile(self, live_fingerprints: set[str], *, complete: bool) -> int:
        """Auto-resolve every auto-derived row whose signal is no longer live.

         A row with ``source == AUTO`` and ``auto_resolve`` set whose fingerprint
         is absent from *live_fingerprints* has its signal cleared — the problem
         it recorded is gone, so it resolves by construction (this is the
         ``auto_resolve`` predicate the spec names). Manual rows and rows with
         ``auto_resolve`` cleared are never touched here. Returns the count
         resolved so the caller can log it.

         *complete* is the caller's statement that every signal source ANSWERED.
        A source that could not be read contributes the same empty slice
         as one reporting all-clear, so on an incomplete observation an absent
         fingerprint is UNKNOWN rather than resolved and nothing is retired. It is
         keyword-ONLY and has no default so a caller cannot omit the question and
         silently retire an issue nothing has fixed.
        """
        if not complete:
            return 0
        stale = self.filter(
            source=KnownIssue.Source.AUTO,
            auto_resolve=True,
            resolved_at__isnull=True,
        ).exclude(fingerprint__in=live_fingerprints)
        return stale.update(resolved_at=timezone.now())

    def resolve_merge_refusal(self, ticket_pk: int) -> int:
        """Close the board's merge-refusal issue for a ticket that has merged, by whatever path."""
        return self.filter(fingerprint=merge_refusal_fingerprint(ticket_pk), resolved_at__isnull=True).update(
            resolved_at=timezone.now()
        )

    def settle_merge_refusal(self, ticket_pk: int) -> None:
        """Close a ticket's merge refusal as it LANDS (the FSM save or a sync's bulk write), never failing the landing.

        The savepoint keeps a failed write from leaving the enclosing transaction unusable for the landing's own writes.
        """
        try:
            with transaction.atomic():
                self.resolve_merge_refusal(ticket_pk)
        except Exception:
            logger.exception("Failed to resolve the merge-refusal issue for ticket %s", ticket_pk)

    def add_manual(self, text: str, *, severity: str = "", overlay: str = "") -> "KnownIssue":
        """Record an operator-authored issue the deterministic signals cannot see.

        A manual row never auto-resolves (``auto_resolve`` is cleared) — only an
        explicit ``dismiss`` closes it. Its fingerprint is unique per row so two
        manual entries with the same text stay distinct.
        """
        now = timezone.now()
        return self.create(
            fingerprint=f"manual:{now.timestamp()}:{text[:64]}",
            summary=text,
            severity=severity or KnownIssue.Severity.WARNING,
            overlay=overlay,
            source=KnownIssue.Source.MANUAL,
            auto_resolve=False,
            first_seen=now,
            last_seen=now,
        )

    def dismiss(self, issue_id: int) -> bool:
        """Acknowledge an open issue by pk — mark it dismissed. False when absent or not dismissable."""
        updated = (
            self.filter(pk=issue_id, dismissed_at__isnull=True)
            .exclude(kind=UNDISMISSABLE_KIND)
            .update(dismissed_at=timezone.now())
        )
        return updated > 0


class KnownIssue(models.Model):
    """One durable operational-health issue (auto-derived or operator-added)."""

    Severity = FindingSeverity

    class Source(models.TextChoices):
        AUTO = "auto", "Auto-derived"
        MANUAL = "manual", "Manual"

    fingerprint = models.CharField(max_length=255, unique=True)
    overlay = models.CharField(max_length=100, blank=True, default="")
    kind = models.CharField(max_length=64, blank=True, default="")
    severity = models.CharField(max_length=16, choices=Severity.choices, default=Severity.WARNING)
    summary = models.CharField(max_length=SUMMARY_CHARS)
    evidence_url = models.CharField(max_length=1000, blank=True, default="")
    source = models.CharField(max_length=8, choices=Source.choices, default=Source.AUTO)
    auto_resolve = models.BooleanField(default=True)
    first_seen = models.DateTimeField(default=timezone.now)
    last_seen = models.DateTimeField(default=timezone.now)
    resolved_at = models.DateTimeField(null=True, blank=True)
    dismissed_at = models.DateTimeField(null=True, blank=True)
    day_count = models.PositiveIntegerField(default=0, db_default=0)
    counted_on = models.DateField(null=True, blank=True)

    objects: ClassVar[KnownIssueManager] = KnownIssueManager()

    class Meta:
        db_table = "teatree_known_issue"
        ordering: ClassVar = ["severity", "first_seen"]

    def __str__(self) -> str:
        return f"known-issue<{self.severity}:{self.fingerprint}>"

    @property
    def is_open(self) -> bool:
        """True while the issue is neither resolved nor dismissed."""
        return self.resolved_at is None and self.dismissed_at is None

"""Bot→user Slack notification audit row.

One row per ``notify_user(...)`` call, keyed by ``idempotency_key`` so a
retried turn (same session+turn) does not double-DM. The unique-key
collapse provides at-least-once delivery with happy-path dedup, not
exactly-once. A bot→user notification is a direct DM the agent
issues *to its own operator* outside the active CLI session.

Out of scope: posts made *on the user's behalf* to colleagues/customers
(those route through ``Replier`` / ``ReplyDispatch`` and the on-behalf
gates). This model only audits notifications the bot sends
*to* the user.
"""

import enum
from collections.abc import Iterable
from datetime import datetime, timedelta
from typing import ClassVar

from django.db import IntegrityError, models, transaction
from django.db.models import Q
from django.utils import timezone

from teatree.core.modelkit.advisory_lock import advisory_transaction_lock
from teatree.core.modelkit.notify_policy import ADMIN_AUDIENCE_VALUES, DEFAULT_DELIVERY_DETAILS, DeliveryDetails
from teatree.core.modelkit.reask_cadence import REMINDER_KEY_PREFIX


class DeliveryClaim(enum.StrEnum):
    """Outcome of an atomic ``BotPing.claim_delivery`` (the dedup CAS)."""

    ALREADY_SENT = "already_sent"
    IN_FLIGHT = "in_flight"
    REFUSED = "refused"


class BotPingQuerySet(models.QuerySet):
    def sent_text_prunable(self, cutoff: datetime) -> "BotPingQuerySet":
        return self.filter(
            status__in=(BotPing.Status.SENT, BotPing.Status.SENT_UNVERIFIED), posted_at__lt=cutoff
        ).exclude(text="")


class BotPing(models.Model):
    """One bot→user Slack notification (answer / question / info)."""

    class Kind(models.TextChoices):
        ANSWER = "answer", "Answer"
        QUESTION = "question", "Question"
        INFO = "info", "Info"

    class Status(models.TextChoices):
        SENDING = "sending", "Sending (delivery claimed, in flight)"
        SENT = "sent", "Sent"
        # A fallback direct send that returned a message ts (so the DM almost
        # certainly landed) but whose round-trip verification read could not
        # confirm it. Terminal and NON-recoverable: it must never trigger a
        # re-post — the message was sent, only the confirmation read failed —
        # so a retry stands down rather than double-posting.
        SENT_UNVERIFIED = "sent_unverified", "Sent (unconfirmed round-trip read)"
        NOOP = "noop", "Noop (no backend)"
        FAILED = "failed", "Failed"
        EXPIRED = "expired", "Expired (re-delivery abandoned)"
        # An INTERNAL-audience notification: logged + terminally recorded, never
        # DM'd and never re-delivered. The deny-by-default counterpart to SENT.
        LOGGED = "logged", "Logged (internal audience, never DM'd)"
        # An owner-audience STATUS signal the push/pull classifier routed away from
        # the DM. Terminal and never re-delivered — the owner reads it on the
        # pulled surface, so re-attempting delivery would defeat the routing.
        PULLED = "pulled", "Pulled (status signal, read on demand)"
        REFUSED = "refused", "Refused (breaks the admin message rules)"

    class Transport(models.TextChoices):
        """Which delivery path actually landed the DM.

        ``PRIMARY`` is the canonical ``notify_user`` path; ``FALLBACK`` is
        the direct, round-trip-verified messaging-backend send the wrapper
        falls back to when the primary returns ``did not deliver`` (the
        silent-rc=1 class). ``UNSET`` covers rows written by the
        plain ``notify_user`` egress that does not go through the wrapper.
        """

        UNSET = "", "Unset (direct notify_user)"
        PRIMARY = "primary", "Primary (notify_user)"
        FALLBACK = "fallback", "Fallback (direct verified send)"

    _RECOVERABLE: ClassVar = {Status.FAILED, Status.NOOP}

    # A SENDING row is a delivery claim held while the DM is in flight. A
    # crash between claim and finalize strands it; left forever-SENDING it
    # would block every later same-key call (day-granular keys like
    # ``loops_tick_errors:{utc_day}`` are reused all day). A SENDING row
    # older than this is treated as a crashed claim and becomes recoverable;
    # a fresher one is a genuine concurrent in-flight delivery and still
    # blocks. Comfortably exceeds any real single delivery (sub-second) while
    # staying well under the loop tick interval so recovery lands next tick.
    SENDING_STALE_AFTER: ClassVar = timedelta(seconds=300)
    #: The same refused text is tried again under its key at most once a day; another text goes at once.
    REFUSED_HOLD: ClassVar = timedelta(days=1)

    # A recoverable INFO row gets at most this many re-delivery attempts
    # before it is terminally EXPIRED. The cross-tick drain bumps
    # ``attempts`` each tick a row is attempted but does not deliver; once
    # the cap is reached the row is abandoned so it can never grind every
    # tick forever (the no-backend NOOP that re-records under the
    # same key and re-queues indefinitely).
    MAX_REDELIVERY_ATTEMPTS: ClassVar = 5

    # An operator notification, not a message queue: a stranded INFO DM
    # older than this is stale noise, not an in-flight delivery. The drain
    # terminally EXPIRES it WITHOUT delivery so a weeks-old notification can
    # never surface in the user's DM (the worse failure if the
    # re-claim path ever started working).
    REDELIVERY_AGE_CUTOFF: ClassVar = timedelta(hours=72)

    idempotency_key = models.CharField(max_length=255, unique=True)
    kind = models.CharField(max_length=16, choices=Kind.choices)
    status = models.CharField(max_length=16, choices=Status.choices)
    # Notification-relevance audience (:mod:`teatree.core.modelkit.notify_policy`). Only
    # owner-audience rows are re-delivered; INTERNAL / empty (pre-migration) rows
    # are terminally expired. Blank for rows written before the policy landed.
    audience = models.CharField(max_length=32, blank=True, default="")
    text = models.TextField()
    blocks_digest = models.CharField(max_length=64, blank=True, default="", db_default="")
    channel_ref = models.CharField(max_length=255, blank=True)
    posted_ts = models.CharField(max_length=64, blank=True)
    permalink = models.URLField(max_length=512, blank=True)
    error_message = models.TextField(blank=True)
    transport = models.CharField(max_length=16, choices=Transport.choices, blank=True, default="")
    attempts = models.PositiveIntegerField(default=0)
    #: A notice for every admin: a re-delivery goes where the first send went, never to one admin's chat.
    factory_wide = models.BooleanField(default=False)
    posted_at = models.DateTimeField(default=timezone.now)
    objects = BotPingQuerySet.as_manager()

    class Meta:
        db_table = "teatree_bot_ping"
        ordering: ClassVar = ["-posted_at"]
        indexes: ClassVar = [
            models.Index(fields=["kind", "posted_at"]),
            models.Index(fields=["status", "posted_at"]),
        ]

    def __str__(self) -> str:
        return f"BotPing[{self.kind}/{self.status}] {self.idempotency_key}"

    @classmethod
    def is_stale_sending(cls, status: str, posted_at: datetime, *, now: datetime | None = None) -> bool:
        """Whether a row is a STALE SENDING claim (a crashed, abandonable claim).

        The single source of truth for the staleness rule, shared by
        :meth:`claim_delivery` and the fallback's recoverability check so the
        rule can never drift between them. ``True`` iff the row is SENDING and
        older than :attr:`SENDING_STALE_AFTER` — its owner crashed before
        finalizing. A fresher SENDING is a genuine concurrent in-flight
        delivery and still blocks. Non-SENDING statuses are never "stale
        sending".
        """
        if status != cls.Status.SENDING:
            return False
        moment = now or timezone.now()
        return posted_at <= moment - cls.SENDING_STALE_AFTER

    @classmethod
    def redeliverable_q(cls, *, now: datetime | None = None) -> Q:
        """Rows reclaimable from the ledger alone. A refusal requires a fresh payload from its producer."""
        stale_before = (now or timezone.now()) - cls.SENDING_STALE_AFTER
        return (
            Q(status__in=tuple(cls._RECOVERABLE))
            | Q(status=cls.Status.SENT, posted_ts="")
            | Q(status=cls.Status.SENDING, posted_at__lte=stale_before)
        )

    @classmethod
    def recoverable_info(cls, *, limit: int = 50) -> "models.QuerySet[BotPing]":
        """INFO rows that never delivered and can be re-attempted on a later tick.

        The durable backlog the cross-tick re-delivery drain (:func:`teatree.
        core.notify.drain_undelivered_notifies`) consumes. A bot→user INFO DM
        fired from a sub-agent shell with no reachable backend (``pass`` /
        ``gpg`` unavailable in the restricted sub-agent PATH) lands as a NOOP
        row; a configured backend whose send broke lands as FAILED; a claim
        whose owner crashed before finalizing strands a SENDING row. All three
        are re-deliverable once a tick runs in a context with a working backend
        — that is exactly the recoverability set :meth:`claim_delivery` already
        replaces, scoped here to the INFO kind (QUESTION rows are drained
        separately by :func:`drain_deferred_questions`).

        Excludes rows that must never re-deliver again: a row whose
        :attr:`attempts` reached :attr:`MAX_REDELIVERY_ATTEMPTS`, and a row
        older than :attr:`REDELIVERY_AGE_CUTOFF` (stale operator noise). Both
        are terminally EXPIRED by :meth:`expire_stale_info` rather than retried
        forever. A terminal EXPIRED/SENT row is excluded by status. A fresh
        SENDING row is a genuine in-flight delivery and is excluded.

        Only rows whose :attr:`audience` the owner actually reads (the
        :data:`~teatree.core.modelkit.notify_policy.ADMIN_AUDIENCE_VALUES` set) are
        re-deliverable: an INTERNAL row is a log-only notification and a
        pre-migration row (blank ``audience``) is unclassified, so both are
        excluded here and terminally expired by :meth:`expire_stale_info`
        rather than surfacing late in the owner's DM.
        """
        moment = timezone.now()
        age_cutoff = moment - cls.REDELIVERY_AGE_CUTOFF
        return (
            cls.objects.filter(kind=cls.Kind.INFO, audience__in=ADMIN_AUDIENCE_VALUES)
            .filter(cls.redeliverable_q(now=moment))
            .filter(posted_at__gt=age_cutoff, attempts__lt=cls.MAX_REDELIVERY_ATTEMPTS)
            .order_by("posted_at", "pk")[:limit]
        )

    @classmethod
    def expire_stale_info(cls, *, now: datetime | None = None) -> int:
        """Terminally EXPIRE recoverable INFO rows that must never re-deliver.

        Three cases, all abandoned WITHOUT a delivery attempt: a row older than
        :attr:`REDELIVERY_AGE_CUTOFF` (a weeks-stale operator notification that
        must never reach the user's DM late), a row whose :attr:`attempts`
        reached :attr:`MAX_REDELIVERY_ATTEMPTS` (the bound that stops unbounded
        per-tick grinding when the backend never resolves), and a
        NON-owner-audience row — an INTERNAL notification or a pre-migration row
        with a blank ``audience`` — which is log-only and must never be
        re-delivered regardless of age.

        Idempotent: only rows in the recoverable set (NOOP/FAILED/stale-SENDING,
        INFO kind) are touched, and the update is a single conditional write, so
        a second pass over an already-EXPIRED row is a no-op. Returns the number
        of rows expired.
        """
        moment = now or timezone.now()
        age_cutoff = moment - cls.REDELIVERY_AGE_CUTOFF
        too_old = Q(posted_at__lte=age_cutoff)
        too_many = Q(attempts__gte=cls.MAX_REDELIVERY_ATTEMPTS)
        not_owner = ~Q(audience__in=ADMIN_AUDIENCE_VALUES)
        return (
            cls.objects.filter(kind=cls.Kind.INFO)
            .filter(cls.redeliverable_q(now=moment))
            .filter(too_old | too_many | not_owner)
            .update(status=cls.Status.EXPIRED)
        )

    @classmethod
    def compactable(cls, cutoff: datetime, *, now: datetime | None = None) -> "models.QuerySet[BotPing]":
        """Rows posted before *cutoff* whose payload no send path reads again.

        Only ``text`` and ``error_message`` may be blanked: dedup reads the key and status, and
        some keys are not date-scoped, so deleting the row would re-arm the DM. A SENDING row
        this old is a stale claim, so ``redeliverable_q`` already keeps it.
        """
        return (
            cls.objects.filter(posted_at__lt=cutoff)
            .exclude(cls.redeliverable_q(now=now))
            .exclude(text="", error_message="")
        )

    @classmethod
    def compact(cls, rows: "models.QuerySet[BotPing]") -> int:
        """Blank the payload of *rows*, keeping the key and status that dedup reads."""
        return rows.update(text="", error_message="")

    @classmethod
    def delivered_keys(cls, keys: Iterable[str]) -> set[str]:
        """Which of *keys* the ledger has DELIVERED; an undelivered one stays a candidate to retry."""
        return set(
            cls.objects.filter(idempotency_key__in=list(keys), status=cls.Status.SENT).values_list(
                "idempotency_key", flat=True
            )
        )

    @classmethod
    def bump_attempt(cls, idempotency_key: str) -> None:
        """Record one consumed re-delivery attempt that did not deliver.

         Incremented by the drain when a recoverable row was attempted but did
         not deliver (the backend did not resolve, or a configured send failed).
         Keyed by ``idempotency_key`` rather than pk because a failed delivery
         through :meth:`claim_delivery` deletes the recoverable row and recreates
         a fresh one under the same key — the pk changes but the key does not.
         :meth:`claim_delivery` carries the prior ``attempts`` onto the recreated
         row so this bump lands on the accumulated count, not a reset-to-zero row;
         without that the failed-delivery path would re-record at ``attempts=1``
         every tick and the :attr:`MAX_REDELIVERY_ATTEMPTS` bound would never trip.
        Drives that bound so a row that can never deliver is EXPIRED
         rather than retried forever. An ``F`` expression so concurrent drains
         never lose a count.
        """
        cls.objects.filter(idempotency_key=idempotency_key).update(attempts=models.F("attempts") + 1)

    @classmethod
    def _record_undelivered(cls, idempotency_key: str, *, kind: str, text: str, audience: str, status: str) -> None:
        """Terminally record a notification that will never be DM'd, under *status*.

        Idempotent on ``idempotency_key`` (``get_or_create``) so a per-tick re-flag of
        the same signal never accumulates rows.
        """
        try:
            with transaction.atomic():
                cls.objects.get_or_create(
                    idempotency_key=idempotency_key,
                    defaults={"kind": kind, "status": status, "text": text, "audience": audience},
                )
        except IntegrityError:
            pass

    @classmethod
    def record_logged(cls, idempotency_key: str, *, kind: str, text: str, audience: str) -> None:
        """Terminally record an INTERNAL-audience notification — logged, never DM'd.

        The deny-by-default sink for :attr:`~teatree.core.modelkit.notify_policy.NotifyAudience.INTERNAL`
        notifications: :func:`teatree.core.notify.notify_user` short-circuits BEFORE
        any backend resolution and calls this so a durable LOGGED audit row exists
        without a DM.
        """
        cls._record_undelivered(idempotency_key, kind=kind, text=text, audience=audience, status=cls.Status.LOGGED)

    @classmethod
    def record_pulled(cls, idempotency_key: str, *, kind: str, text: str, audience: str) -> None:
        """Terminally record an owner-audience STATUS signal — kept, never DM'd.

        The row is the pulled surface's whole content: the text, the key and the audience
        are preserved exactly as the caller passed them, so routing a signal away from the
        DM loses nothing — only the Slack post is suppressed.
        """
        cls._record_undelivered(idempotency_key, kind=kind, text=text, audience=audience, status=cls.Status.PULLED)

    @classmethod
    def claim_delivery(
        cls,
        idempotency_key: str,
        *,
        kind: str,
        text: str,
        details: DeliveryDetails = DEFAULT_DELIVERY_DETAILS,
    ) -> int | DeliveryClaim:
        """Atomically claim the right to deliver one DM for ``idempotency_key``.

        The dedup CAS that closes the ``notify_user`` double-DM TOCTOU: the
        pre-claim guard was a bare ``filter → first → delete`` that two
        concurrent ticks both passed, then both delivered. This mirrors the
        ``OnBehalfApproval.consume`` / ``LoopLease.acquire`` doctrine — a
        ``select_for_update`` re-read inside one ``transaction.atomic``, so the
        second tick blocks on the row lock until the first commits its claim,
        then observes the now-``SENDING`` row and stands down. An advisory lock on the
        key serializes the claims of a key with no row yet, which no row lock can.

        Outcomes: ``ALREADY_SENT`` — a terminal SENT row with a Slack ts exists (the caller
        no-ops, the idempotent success); ``IN_FLIGHT`` — a fresh SENDING claim
        held by a concurrent tick (the caller stands down, no DM); ``REFUSED`` — the
        admin rules refused the same payload under this key less than :attr:`REFUSED_HOLD` ago (no DM); an integer
        — the returned claim ID identifies the row this caller must deliver, then finalize the SENDING row via
        :meth:`finalize_sent` / :meth:`finalize_failed`. A recoverable row
        (FAILED/NOOP, or a STALE SENDING whose owner crashed before
        finalizing — see :meth:`is_stale_sending`) is replaced by the fresh
        SENDING claim so a retry still re-delivers; its ``attempts`` count is
        carried onto the fresh row so the :attr:`MAX_REDELIVERY_ATTEMPTS` bound
        accumulates across delete-recreate cycles rather than resetting.
        """
        with transaction.atomic():
            advisory_transaction_lock(f"bot-ping-claim:{idempotency_key}")
            row = cls.objects.select_for_update().filter(idempotency_key=idempotency_key).first()
            prior_attempts = 0
            if row is not None:
                if row.status == cls.Status.SENT and row.posted_ts:
                    return DeliveryClaim.ALREADY_SENT
                if row.status == cls.Status.REFUSED and row.refusal_still_holds(text, details.blocks_digest):
                    return DeliveryClaim.REFUSED
                # A SENT row with no Slack ts proves no delivery, so a retry delivers it.
                recoverable = (
                    row.status in cls._RECOVERABLE
                    or row.status in {cls.Status.SENT, cls.Status.REFUSED}
                    or cls.is_stale_sending(row.status, row.posted_at)
                )
                if not recoverable:
                    return DeliveryClaim.IN_FLIGHT
                prior_attempts = row.attempts
                row.delete()
            return cls.objects.create(
                idempotency_key=idempotency_key,
                kind=kind,
                status=cls.Status.SENDING,
                text=text,
                blocks_digest=details.blocks_digest,
                audience=details.audience,
                attempts=prior_attempts,
                factory_wide=details.factory_wide,
            ).pk

    def refusal_still_holds(self, text: str, blocks_digest: str = "") -> bool:
        # A reminder's date is part of its key, and its wording changes as the cards age.
        return self.idempotency_key.startswith(REMINDER_KEY_PREFIX) or (
            self.text == text
            and self.blocks_digest == blocks_digest
            and self.posted_at > timezone.now() - self.REFUSED_HOLD
        )

    @classmethod
    def release_unsent(cls, idempotency_key: str, *, including_in_flight: bool = False) -> int:
        """Free *idempotency_key* for a new claim when its row never reached Slack; ``0`` rows when one did.

        A failed, parked, abandoned (EXPIRED) or stale-claimed row is deleted, so a caller that owns its own retry
        policy, such as the daily reminder, is not held off by a terminal row nobody can re-claim. A row that
        delivered or was refused stays, and so does a fresh SENDING claim unless the caller owns it
        (*including_in_flight*).
        """
        unsent = cls.redeliverable_q() | Q(status=cls.Status.EXPIRED, posted_ts="")
        if including_in_flight:
            unsent |= Q(status=cls.Status.SENDING)
        return cls.objects.filter(unsent, idempotency_key=idempotency_key).delete()[0]

    @classmethod
    def finalize_claim(cls, claim_id: int, *, status: Status, **fields: str) -> None:
        with transaction.atomic():
            cls.objects.filter(pk=claim_id, status=cls.Status.SENDING).update(status=status, **fields)

    @classmethod
    def finalize_sent(
        cls,
        claim_id: int,
        *,
        channel_ref: str,
        posted_ts: str,
        permalink: str,
    ) -> None:
        """Stamp the claimed SENDING row terminal-SENT after a confirmed delivery."""
        cls.finalize_claim(
            claim_id,
            status=cls.Status.SENT,
            channel_ref=channel_ref,
            posted_ts=posted_ts,
            permalink=permalink,
        )

    @classmethod
    def finalize_failed(cls, claim_id: int, *, error: str, refused: bool = False) -> None:
        """Stamp the claimed SENDING row FAILED or hold a refused payload."""
        cls.finalize_claim(
            claim_id,
            status=cls.Status.REFUSED if refused else cls.Status.FAILED,
            error_message=error,
        )

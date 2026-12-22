"""Inbound-event queue predicates — the drain, retry, prune and dead-letter views.

Split out of :mod:`teatree.core.managers` (which holds the ticket / worktree /
task lifecycle) because the inbound queue is a separate concern: it answers
"what is still owed a drain" rather than "where is this unit of work".
"""

from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta

from django.db import models
from django.db.models import F, Min, Q, Window
from django.db.models.functions import Now, RowNumber
from django.utils import timezone

from teatree.core.intake.github_events import LIFECYCLE_EVENT_NAMES
from teatree.utils.forge import FORGES

__all__ = ["HANDLING_LEASE", "REPLAY_WINDOW", "IncomingEventQuerySet", "ReplyDispatchQuerySet"]

HANDLING_LEASE = timedelta(seconds=120)

#: A delivery whose event time is older than this is neither handled nor evidence the webhook is delivering.
REPLAY_WINDOW = timedelta(days=7)

#: A webhook receipt is evidence only for a forge whose receiver route still exists; any other is history.
WEBHOOK_RECEIVER_SOURCES = FORGES

#: Neither drained nor poisoned — the in-flight boundary both the drain and the
#: pruner key on, so they can never disagree about what is still owed.
_UNSETTLED = Q(processed_at__isnull=True, dead_lettered_at__isnull=True)
_SETTLED_FORGE = Q(source__in=FORGES, processed_at__isnull=False, dead_lettered_at__isnull=True)
#: The App's lifecycle deliveries carry no time of their own, so only their kept row tells a late replay from news.
_KEPT_FOR_REPLAY = Q(source="github", event_name__in=LIFECYCLE_EVENT_NAMES)


class IncomingEventQuerySet(models.QuerySet):
    @staticmethod
    def is_settled_forge(source: str, *, settled: bool = True, dead_lettered: bool) -> bool:
        return source in FORGES and settled and not dead_lettered

    def forge_identity_rows(self, cutoff: datetime) -> models.QuerySet:
        return self.prunable(cutoff).filter(_SETTLED_FORGE)

    def non_identity_prunable_rows(self, cutoff: datetime) -> models.QuerySet:
        return self.prunable(cutoff).exclude(_SETTLED_FORGE)

    def unsettled(self) -> models.QuerySet:
        return self.filter(_UNSETTLED)

    def oldest_unsettled_at(self) -> datetime | None:
        return self.unsettled().aggregate(oldest=Min("received_at"))["oldest"]

    def unprocessed(self, now: datetime | None = None) -> models.QuerySet:
        """Events still awaiting a drain: un-processed, not dead-lettered, and due.

        A failed drain (:meth:`IncomingEvent.record_failure`) leaves the event
        un-processed but stamps a backoff ``next_retry_at`` and, past the attempt
        cap, a ``dead_lettered_at``. Excluding both here is what lets the scanner
        retry a transient failure without re-firing it every tick and drop a
        dead-lettered poison out of the queue rather than block behind it.
        """
        moment = now or timezone.now()
        return self.unsettled().filter(Q(next_retry_at__isnull=True) | Q(next_retry_at__lte=moment))

    def drain_batch(self, limit: int, *, budgeted: Iterable[tuple[str, str]], per_key: int) -> models.QuerySet:
        # A preset-deferred row keeps next_retry_at None, so uncapped its key would fill every oldest-first batch.
        due = self.unprocessed().order_by("received_at", "pk")
        capped = Q()
        for source, event_name in budgeted:
            capped |= Q(source=source, event_name=event_name)
        if not capped:
            return due[:limit]
        rank = Window(RowNumber(), partition_by=[F("source"), F("event_name")], order_by=[F("received_at"), F("pk")])
        return due.annotate(key_rank=rank).filter(~capped | Q(key_rank__lte=per_key))[:limit]

    def claim_for_handling(self, pk: int, now: datetime) -> bool:
        return self.claim_until(pk, now) is not None

    def claim_until(self, pk: int, now: datetime) -> datetime | None:
        """Return the deadline written by the winning claim, so only its holder can settle it."""
        deadline = now + HANDLING_LEASE
        return deadline if self.unprocessed(now).filter(pk=pk).update(next_retry_at=deadline) else None

    def owned_for_handling(self, pk: int, deadline: datetime) -> models.QuerySet:
        """Evaluate ownership at each statement, including after a slow reaction or dispatch."""
        return self.unsettled().filter(pk=pk, next_retry_at=deadline, next_retry_at__gt=Now())

    def prunable(self, cutoff: datetime) -> models.QuerySet:
        # Settled events before *cutoff*, safe to delete. Excludes the _UNSETTLED
        # boundary itself (drained/dead-lettered) — NOT unprocessed(): a not-yet-due backoff
        # row is still in-flight and must never be pruned however old.
        return self.exclude(_UNSETTLED).exclude(_KEPT_FOR_REPLAY).filter(received_at__lt=cutoff)

    def take_over(self, key: str, origins: Iterable[str], fields: Mapping[str, object]) -> int | None:
        """Give *key*'s row held by one of *origins* the *fields* of a better-trusted record; its pk, or None.

        One conditional UPDATE, so of two such records racing only one takes the row.
        """
        held = list(origins)
        row = self.filter(idempotency_key=key, origin__in=held).values_list("pk", flat=True).first()
        if row is None or self.filter(pk=row, origin__in=held).update(**fields) != 1:
            return None
        return row

    def dead_lettered(self) -> models.QuerySet:
        """Poisoned events that exhausted their retries — the dead-letter view."""
        return self.filter(dead_lettered_at__isnull=False).order_by("-dead_lettered_at", "-pk")


class ReplyDispatchQuerySet(models.QuerySet):
    """QuerySet retained for the ReplyDispatch manager."""

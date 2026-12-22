from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from django.db import models
from django.db.models import F, Max
from django.db.models.functions import Coalesce
from django.utils import timezone

if TYPE_CHECKING:
    from teatree.core.models import Task, TaskAttempt


class RunGrantDeliveryManager(models.Manager["RunGrantDelivery"]):
    RETENTION = timedelta(days=30)

    def record_minted(self, task: "Task", token_hash: str) -> "RunGrantDelivery":
        self.filter(recorded_at__lt=timezone.now() - self.RETENTION).delete()
        return self.create(task=task, token_hash=token_hash, outcome=RunGrantDelivery.Outcome.MINTED)

    def mark_delivered(self, token_hash: str, at: datetime) -> None:
        self.filter(token_hash=token_hash, outcome=RunGrantDelivery.Outcome.MINTED).update(
            outcome=RunGrantDelivery.Outcome.DELIVERED, delivered_at=at
        )

    def record_outcome(
        self, task: "Task", outcome: "RunGrantDelivery.Outcome", reason: str, *, token_hash: str = ""
    ) -> "RunGrantDelivery":
        row = self.filter(task=task, token_hash=token_hash).order_by("-pk").first() if token_hash else None
        if row is None:
            return self.create(task=task, token_hash=token_hash, outcome=outcome, reason=reason)
        row.outcome, row.reason = outcome, reason
        row.save(update_fields=["outcome", "reason"])
        return row

    def attach_attempt(self, token_hash: str, attempt: "TaskAttempt") -> None:
        self.filter(token_hash=token_hash, attempt__isnull=True).update(attempt=attempt)

    def record_settlement(self, row: "RunGrantDelivery", attempt: "TaskAttempt") -> None:
        self.filter(pk=row.pk).update(attempt=attempt)

    def losses(self, task: "Task") -> int:
        return self.filter(task=task, outcome__in=RunGrantDelivery.DEFECTS).count()

    def waits_since_delivery(self, task: "Task") -> int:
        rows = self.filter(task=task)
        delivered = rows.filter(outcome=RunGrantDelivery.Outcome.DELIVERED).aggregate(last=Max("pk"))["last"] or 0
        return rows.filter(outcome=RunGrantDelivery.Outcome.DEFERRED, pk__gt=delivered).count()

    def defects_since(self, since: datetime) -> models.QuerySet["RunGrantDelivery"]:
        return self.filter(outcome__in=RunGrantDelivery.DEFECTS, recorded_at__gte=since)

    def occurred_since(
        self, outcome: "RunGrantDelivery.Outcome", since: datetime
    ) -> models.QuerySet["RunGrantDelivery"]:
        # mark_delivered keeps recorded_at at mint time, so a delivery is dated by delivered_at.
        moment = (
            Coalesce("delivered_at", "recorded_at")
            if outcome == RunGrantDelivery.Outcome.DELIVERED
            else F("recorded_at")
        )
        return self.filter(outcome=outcome).annotate(occurred_at=moment).filter(occurred_at__gte=since)

    def newest(self, outcome: "RunGrantDelivery.Outcome", since: datetime) -> datetime | None:
        return self.occurred_since(outcome, since).aggregate(newest=Max("occurred_at"))["newest"]


class RunGrantDelivery(models.Model):
    """Whether the bridge grant minted for one dispatch reached its child, and what became of the run."""

    class Outcome(models.TextChoices):
        MINTED = "minted"
        DELIVERED = "delivered"
        DEFERRED = "deferred"
        NOT_DELIVERED = "not_delivered"
        RAN_WITHOUT_GRANT = "ran_without_grant"

    DEFECTS = (Outcome.NOT_DELIVERED, Outcome.RAN_WITHOUT_GRANT)
    FAILURE_PREFIX = "bridge_grant_missing:"

    task = models.ForeignKey("core.Task", on_delete=models.CASCADE, related_name="grant_deliveries")
    task_id: int
    attempt = models.ForeignKey(
        "core.TaskAttempt", null=True, blank=True, on_delete=models.SET_NULL, related_name="grant_deliveries"
    )
    token_hash = models.CharField(max_length=64, blank=True, db_index=True)
    outcome = models.CharField(max_length=24, choices=Outcome.choices)
    reason = models.TextField(blank=True)
    recorded_at = models.DateTimeField(auto_now_add=True, db_index=True)
    delivered_at = models.DateTimeField(null=True, blank=True)

    objects = RunGrantDeliveryManager()

    class Meta:
        verbose_name_plural = "run grant deliveries"

    def __str__(self) -> str:
        return f"task {self.task_id} grant {self.outcome}"

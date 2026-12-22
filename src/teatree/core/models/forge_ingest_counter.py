from collections.abc import Iterable
from datetime import datetime
from typing import ClassVar

from django.db import models, transaction
from django.db.models import F, Max, OuterRef, Subquery, Sum


class ForgeIngestCounterQuerySet(models.QuerySet):
    def add(self, *, window_start: datetime, kind: str, count: int) -> None:
        with transaction.atomic():
            row, created = self.get_or_create(window_start=window_start, kind=kind, defaults={"count": count})
            if not created:
                self.filter(pk=row.pk).update(count=F("count") + count)

    def last_windows(self, kinds: Iterable[str]) -> dict[str, datetime]:
        latest = self.filter(kind__in=kinds).values("kind").annotate(latest=Max("window_start"))
        return {row["kind"]: row["latest"] for row in latest}

    def kinds_matching_since(self, pattern: str, since: datetime) -> list[str]:
        return list(
            self.filter(kind__regex=pattern, window_start__gte=since)
            .values_list("kind", flat=True)
            .distinct()
            .order_by("kind")
        )

    def prunable(self, cutoff: datetime) -> models.QuerySet:
        """The windows before *cutoff* except each kind's newest, so a project that once delivered stays watched."""
        newest = self.filter(kind=OuterRef("kind")).order_by("-window_start").values("window_start")[:1]
        return self.annotate(newest=Subquery(newest)).filter(window_start__lt=cutoff).exclude(window_start=F("newest"))

    def counts_since(self, since: datetime) -> dict[str, int]:
        totals = self.filter(window_start__gte=since).values("kind").annotate(total=Sum("count"))
        return {row["kind"]: row["total"] for row in totals}


class ForgeIngestCounter(models.Model):
    """How many inbound forge requests of one kind arrived in one minute; never one row per request."""

    window_start = models.DateTimeField()
    kind = models.CharField(max_length=64)
    count = models.PositiveBigIntegerField(default=0)

    objects = ForgeIngestCounterQuerySet.as_manager()

    class Meta:
        db_table = "teatree_forge_ingest_counter"
        verbose_name_plural = "forge ingest counters"
        constraints: ClassVar = [
            models.UniqueConstraint(fields=["window_start", "kind"], name="uniq_forge_ingest_counter_window_kind")
        ]

    def __str__(self) -> str:
        return f"{self.kind} x{self.count} @ {self.window_start:%Y-%m-%d %H:%M}"

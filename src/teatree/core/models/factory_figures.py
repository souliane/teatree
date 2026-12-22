from collections.abc import Mapping
from datetime import datetime, timedelta

from django.db import models


class FactoryFiguresQuerySet(models.QuerySet):
    def publish(
        self,
        worker: str,
        figures: Mapping[str, object],
        *,
        now: datetime,
        instance_credentials: list[dict[str, str]] | None = None,
        live_sessions: list[Mapping[str, object]] | None = None,
    ) -> None:
        self.update_or_create(
            worker=worker,
            defaults={
                "figures": dict(figures),
                "published_at": now,
                "instance_credentials": instance_credentials,
                "live_sessions": live_sessions,
            },
        )

    def published_within(self, worker: str, window: timedelta, *, now: datetime) -> bool:
        return self.filter(worker=worker, published_at__gt=now - window).exists()

    def newest(self) -> "FactoryFigures | None":
        return self.order_by("-published_at").first()


class FactoryFigures(models.Model):
    worker = models.CharField(max_length=255, unique=True)
    published_at = models.DateTimeField()
    figures = models.JSONField()
    instance_credentials = models.JSONField(null=True, default=None)
    live_sessions = models.JSONField(null=True, default=None)

    objects = FactoryFiguresQuerySet.as_manager()

    class Meta:
        db_table = "teatree_factory_figures"
        verbose_name_plural = "factory figures"

    def __str__(self) -> str:
        return f"factory figures of {self.worker}"

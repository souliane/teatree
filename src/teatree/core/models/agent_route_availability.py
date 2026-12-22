from datetime import datetime, timedelta

from django.db import models, transaction

_ROUTE_FIELDS = ("overlay", "harness", "provider", "model", "phase")

#: How long a failed probe or a route failure with no stated window keeps the route out.
UNAVAILABLE_TTL = timedelta(minutes=2)


def is_long_hold(observed_at: datetime, retry_at: datetime) -> bool:
    """Whether a hold outlasts a failed probe's answer."""
    return retry_at - observed_at > UNAVAILABLE_TTL


class AgentRouteAvailabilityManager(models.Manager["AgentRouteAvailability"]):
    def held(self, now: datetime) -> models.QuerySet["AgentRouteAvailability"]:
        """Routes still kept out at *now* by a hold longer than a failed probe's answer."""
        return (
            self.exclude(unavailable_reason="")
            .filter(retry_at__gt=now)
            .filter(retry_at__gt=models.F("observed_at") + UNAVAILABLE_TTL)
            .order_by("retry_at", "pk")
        )

    @transaction.atomic
    def forget_harness(self, harness: str) -> int:
        """Drop every observation of *harness*: its credential was replaced, so none of its holds stand."""
        deleted, _ = self.filter(harness=harness).delete()
        account_deleted, _ = AgentAccountRouteAvailability.objects.filter(harness=harness).delete()
        return deleted + account_deleted


class _RouteObservation(models.Model):
    overlay = models.CharField(max_length=128, blank=True, default="")
    harness = models.CharField(max_length=128)
    provider = models.CharField(max_length=128, blank=True, default="")
    model = models.CharField(max_length=255)
    phase = models.CharField(max_length=128, blank=True, default="")
    unavailable_reason = models.TextField(blank=True, default="")
    observed_at = models.DateTimeField()
    retry_at = models.DateTimeField()

    class Meta:
        abstract = True

    def __str__(self) -> str:
        return f"{self.overlay}:{self.harness}:{self.provider}:{self.model}:{self.phase}"


class AgentRouteAvailability(_RouteObservation):
    objects = AgentRouteAvailabilityManager()

    class Meta:
        db_table = "teatree_agentrouteavailability"
        verbose_name_plural = "agent route availabilities"
        constraints = (
            models.UniqueConstraint(
                fields=_ROUTE_FIELDS,
                name="uniq_agent_route_availability",
            ),
        )


class AgentAccountRouteAvailability(_RouteObservation):
    """Keep signing-pool holds outside the route table still written by previous workers."""

    account_owner = models.CharField(max_length=255)

    class Meta:
        db_table = "teatree_agentaccountrouteavailability"
        verbose_name_plural = "agent account route availabilities"
        constraints = (
            models.UniqueConstraint(fields=(*_ROUTE_FIELDS, "account_owner"), name="uniq_agent_account_route"),
        )

"""What the last tick read and decided for each open own merge request."""

import datetime as dt
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import ClassVar

from django.db import models
from django.utils import timezone

#: A head red for MORE than this many consecutive ticks with nothing acting on it is a fault.
FAULT_AFTER_RED_TICKS = 3

#: A row unseen for this long describes a merge request the scanner no longer lists.
STALE_AFTER = dt.timedelta(hours=1)

#: Pipeline states in which the forge is still working: neither settled nor failed.
IN_PROGRESS_CI = frozenset({"running", "pending", "created", "preparing", "waiting_for_resource", "scheduled"})


class OwnMrDecision(models.TextChoices):
    NO_ACTION = "no_action", "No action"
    ROUND_IN_FLIGHT = "round_in_flight", "Fix round in flight"
    OWNER_CARD = "owner_card_posted", "Owner card posted"


@dataclass(frozen=True, slots=True)
class OwnMrObservation:
    """One tick's read of one merge request — the manager's write unit."""

    pr_url: str
    head_sha: str
    ci_status: str
    red: bool
    decision: OwnMrDecision
    reason: str
    overlay: str = ""
    facts: Mapping[str, object] | None = None


class OwnMrStatusManager(models.Manager["OwnMrStatus"]):
    def record(self, observation: OwnMrObservation, *, now: dt.datetime | None = None) -> "OwnMrStatus":
        """Fold one tick in: red ticks count per head, and a head's facts stay until a new head replaces them."""
        moment = now or timezone.now()
        row, _ = self.get_or_create(pr_url=observation.pr_url, defaults={"last_seen_at": moment})
        same_head = row.head_sha == observation.head_sha
        facts = {**(row.facts if same_head else {}), **(observation.facts or {})}
        row.red_ticks = (row.red_ticks + 1 if same_head else 1) if observation.red else 0
        row.head_sha = observation.head_sha
        row.ci_status = observation.ci_status
        row.pipeline_id = str(facts.get("pipeline_id") or "")
        row.facts = dict(facts)
        row.decision = observation.decision
        row.reason = observation.reason
        row.overlay = observation.overlay or row.overlay
        row.last_seen_at = moment
        row.save()
        return row

    def forget_departed(self, *, now: dt.datetime | None = None) -> int:
        deleted, _ = self.filter(last_seen_at__lt=(now or timezone.now()) - STALE_AFTER).delete()
        return deleted

    def current(self, *, now: dt.datetime | None = None) -> models.QuerySet["OwnMrStatus"]:
        return self.filter(last_seen_at__gte=(now or timezone.now()) - STALE_AFTER).order_by("pr_url")

    def pipeline_running(self, pr_urls: Iterable[str], *, now: dt.datetime | None = None) -> bool:
        return self.current(now=now).filter(pr_url__in=pr_urls, ci_status__in=IN_PROGRESS_CI).exists()

    def red(self, *, now: dt.datetime | None = None) -> models.QuerySet["OwnMrStatus"]:
        return self.current(now=now).filter(red_ticks__gt=0)

    def stuck(
        self, *, now: dt.datetime | None = None, counting_this_tick: bool = False
    ) -> models.QuerySet["OwnMrStatus"]:
        """Red past the fault bound with nothing acting; *counting_this_tick* counts this tick's red read too."""
        floor = FAULT_AFTER_RED_TICKS - int(counting_this_tick)
        return self.red(now=now).filter(red_ticks__gt=floor, decision=OwnMrDecision.NO_ACTION)


class OwnMrStatus(models.Model):
    """One open own merge request: the head, its pipeline, the facts read, the decision and why."""

    pr_url = models.CharField(max_length=500, unique=True)
    overlay = models.CharField(max_length=64, blank=True, default="")
    head_sha = models.CharField(max_length=64, blank=True, default="")
    ci_status = models.CharField(max_length=32, blank=True, default="")
    pipeline_id = models.CharField(max_length=32, blank=True, default="")
    facts = models.JSONField(default=dict, blank=True)
    decision = models.CharField(max_length=32, choices=OwnMrDecision.choices, default=OwnMrDecision.NO_ACTION)
    reason = models.CharField(max_length=160, blank=True, default="")
    red_ticks = models.PositiveIntegerField(default=0)
    last_seen_at = models.DateTimeField()

    objects: ClassVar[OwnMrStatusManager] = OwnMrStatusManager()

    class Meta:
        db_table = "teatree_own_mr_status"

    def __str__(self) -> str:
        return f"{self.pr_url} @ {self.head_sha[:12]}: {self.reason}"

    def summary(self) -> str:
        head = self.head_sha[:12]
        state = (
            f"red on {head} for {self.red_ticks} tick(s)"
            if self.red_ticks
            else f"{self.ci_status or 'no pipeline'} on {head}"
        )
        merge_status = (self.facts.get("merge_state") or {}).get("merge_status")
        merge = f", merge {merge_status}" if merge_status else ""
        return f"{self.pr_url} {state}, pipeline {self.pipeline_id or 'not read'}{merge}: {self.reason}"

"""One row per scored smoke run, so runs and deployments can be compared over time."""

import re
from typing import TYPE_CHECKING, ClassVar

from django.db import models
from django.utils import timezone

if TYPE_CHECKING:
    from teatree.smoke.smoke_score import Baseline, Recipe, RunFacts, SmokeScore

#: The worker names a run it starts for a deployed version after that version's short commit; an asked-for run does not.
VERSION_LENGTH = 12
_AFTER_A_DEPLOY = rf"-[0-9a-f]{{{VERSION_LENGTH}}}$"
#: The last part of the run id of a run its own loop row started.
SCHEDULED = "nightly"


def how_started(run: str) -> str:
    if run.endswith(f"-{SCHEDULED}"):
        return "on a schedule"
    return "after a deploy" if re.search(_AFTER_A_DEPLOY, run) else "on demand"


class SmokeRunScoreManager(models.Manager["SmokeRunScore"]):
    def record(
        self, *, run: str, instance: str, image: str, facts: "RunFacts", scored: "SmokeScore"
    ) -> "SmokeRunScore":
        """The row of *run*, written once: a second call returns the first row unchanged."""
        row, _created = self.get_or_create(
            run=run,
            defaults={
                "instance": instance,
                "image": image,
                "score": scored.score,
                "verdict": scored.verdict,
                **scored.parts,
                "coverage": scored.coverage,
                "no_baseline": scored.no_baseline,
                "over_cost_ceiling": scored.over_cost_ceiling,
                "recipe_sha": scored.recipe_sha,
                "cost_usd": facts.cost_usd,
                "estimated_share": facts.cost_estimated_share,
                "tokens": facts.tokens,
                "hours": facts.elapsed_hours,
                "worked": facts.worked,
                "failed": facts.failed,
                "blocked": facts.blocked,
                "not_testable": facts.not_testable,
            },
        )
        return row

    def before(self, run: str, instance: str) -> models.QuerySet["SmokeRunScore"]:
        """The earlier runs of *instance* started as *run* was, after a deploy or on demand, newest first."""
        after_a_deploy = models.Q(run__regex=_AFTER_A_DEPLOY)
        same_start = after_a_deploy if re.search(_AFTER_A_DEPLOY, run) else ~after_a_deploy
        return self.filter(same_start, instance=instance).exclude(run=run).order_by("-created_at", "-pk")

    def baseline(self, run: str, instance: str, recipe: "Recipe") -> "Baseline":
        from teatree.smoke.smoke_score import median_baseline

        earlier = self.before(run, instance).values_list("cost_usd", "hours")[: recipe.baseline_runs]
        return median_baseline(list(earlier), recipe)


class SmokeRunScore(models.Model):
    created_at = models.DateTimeField(default=timezone.now)
    run = models.CharField(max_length=128, unique=True)
    instance = models.CharField(max_length=64, blank=True, default="")
    image = models.CharField(max_length=255, blank=True, default="")
    score = models.PositiveSmallIntegerField()
    verdict = models.CharField(max_length=16)
    checks = models.FloatField()
    efficiency = models.FloatField()
    stability = models.FloatField()
    autonomy = models.FloatField()
    delivery = models.FloatField()
    coverage = models.FloatField(default=0.0)
    no_baseline = models.BooleanField(default=False)
    over_cost_ceiling = models.BooleanField(default=False)
    recipe_sha = models.CharField(max_length=64)
    cost_usd = models.FloatField(default=0.0)
    estimated_share = models.FloatField(default=0.0)
    tokens = models.BigIntegerField(default=0)
    hours = models.FloatField(default=0.0)
    worked = models.PositiveIntegerField(default=0)
    failed = models.PositiveIntegerField(default=0)
    blocked = models.PositiveIntegerField(default=0)
    not_testable = models.PositiveIntegerField(default=0)

    objects: ClassVar[SmokeRunScoreManager] = SmokeRunScoreManager()

    class Meta:
        ordering: ClassVar = ["-created_at", "-pk"]
        indexes: ClassVar = [models.Index(fields=["instance", "created_at"], name="smoke_score_instance_idx")]

    def __str__(self) -> str:
        return f"{self.run}: {self.score}"

    @property
    def started(self) -> str:
        return how_started(self.run)

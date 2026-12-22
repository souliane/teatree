"""Append-only score snapshots used by directive verification."""

import dataclasses
from typing import ClassVar, TypedDict, cast

from django.db import models
from django.utils import timezone


class ScoredSignalDict(TypedDict):
    """The wire shape of one :class:`ScoredSignal`."""

    provider_id: str
    status: str
    value: float | None
    normalized: float | None
    weight: float
    covered: bool
    red: bool
    verdict: str


class FactoryScoreDict(TypedDict):
    """The wire shape of a :class:`FactoryScore` — what ``t3 <overlay> recipe score --json`` emits."""

    aggregate: float | None
    verdict: str
    coverage: float
    coverage_floor: float
    recipe_sha: str
    recipe_approved: bool
    window_days: int
    delta_vs_previous: float | None
    delta_vs_last_different_recipe_sha: float | None
    signals: list[ScoredSignalDict]


@dataclasses.dataclass(frozen=True, slots=True)
class ScoredSignal:
    """One signal's contribution to the aggregate: raw + normalised value and its red state."""

    provider_id: str
    status: str
    value: float | None
    normalized: float | None
    weight: float
    covered: bool
    red: bool
    verdict: str

    def to_dict(self) -> ScoredSignalDict:
        return cast("ScoredSignalDict", dataclasses.asdict(self))


@dataclasses.dataclass(frozen=True, slots=True)
class FactoryScore:
    """The recipe-weighted aggregate over registered signals, with provenance + deltas."""

    aggregate: float | None
    verdict: str
    coverage: float
    coverage_floor: float
    recipe_sha: str
    recipe_approved: bool
    window_days: int
    signals: list[ScoredSignal]
    delta_vs_previous: float | None = None
    delta_vs_last_different_recipe_sha: float | None = None

    def to_dict(self) -> FactoryScoreDict:
        return {
            "aggregate": self.aggregate,
            "verdict": self.verdict,
            "coverage": self.coverage,
            "coverage_floor": self.coverage_floor,
            "recipe_sha": self.recipe_sha,
            "recipe_approved": self.recipe_approved,
            "window_days": self.window_days,
            "delta_vs_previous": self.delta_vs_previous,
            "delta_vs_last_different_recipe_sha": self.delta_vs_last_different_recipe_sha,
            "signals": [sig.to_dict() for sig in self.signals],
        }


class FactoryScoreSnapshotManager(models.Manager["FactoryScoreSnapshot"]):
    def record_snapshot(
        self,
        score: "FactoryScore",
        *,
        tree_sha: str = "",
        overlay: str = "",
    ) -> "FactoryScoreSnapshot":
        """Persist one scored read as a snapshot row (the only writer).

        Stamps both provenance keys — ``score.recipe_sha`` and the caller-supplied
        ``tree_sha`` (the HEAD the score was computed against) — plus the deltas
        already resolved on the score, so a snapshot is a self-contained audit
        record binding aggregate → recipe → tree.
        """
        return self.create(
            overlay=overlay,
            window_days=score.window_days,
            recipe_sha=score.recipe_sha,
            tree_sha=tree_sha,
            aggregate=score.aggregate,
            verdict=score.verdict,
            coverage=score.coverage,
            coverage_floor=score.coverage_floor,
            recipe_approved=score.recipe_approved,
            signals=[sig.to_dict() for sig in score.signals],
            delta_vs_previous=score.delta_vs_previous,
            delta_vs_last_different_recipe_sha=score.delta_vs_last_different_recipe_sha,
        )

    def previous(self, *, overlay: str = "") -> "FactoryScoreSnapshot | None":
        """The most recent snapshot in *overlay*'s scope, or ``None``."""
        return self.filter(overlay=overlay).order_by("-created_at", "-pk").first()

    def last_with_different_recipe_sha(self, recipe_sha: str, *, overlay: str = "") -> "FactoryScoreSnapshot | None":
        """The most recent snapshot whose ``recipe_sha`` differs from *recipe_sha*.

        The cross-recipe delta anchor: comparing the current score against the last
        score under a *different* recipe is what prevents a re-weighting from hiding a
        regression behind its own new sha.
        """
        return self.filter(overlay=overlay).exclude(recipe_sha=recipe_sha).order_by("-created_at", "-pk").first()


class FactoryScoreSnapshot(models.Model):
    """One recorded recipe-weighted factory score, with recipe + tree provenance."""

    created_at = models.DateTimeField(default=timezone.now)
    overlay = models.CharField(max_length=64, blank=True, default="")
    window_days = models.IntegerField(default=0)
    recipe_sha = models.CharField(max_length=64)
    tree_sha = models.CharField(max_length=64, blank=True, default="")
    # NULL when the score is untrustworthy (RED): an untrustworthy score is never
    # a number, so its persisted aggregate is NULL, distinct from a real 0.0.
    aggregate = models.FloatField(null=True, blank=True, default=None)
    verdict = models.CharField(max_length=16)
    coverage = models.FloatField(default=0.0)
    coverage_floor = models.FloatField(default=0.0)
    recipe_approved = models.BooleanField(default=False)
    signals = models.JSONField(default=list, blank=True)
    delta_vs_previous = models.FloatField(null=True, blank=True, default=None)
    delta_vs_last_different_recipe_sha = models.FloatField(null=True, blank=True, default=None)

    objects: ClassVar[FactoryScoreSnapshotManager] = FactoryScoreSnapshotManager()

    class Meta:
        db_table = "teatree_factory_score_snapshot"
        ordering: ClassVar = ["-created_at"]
        indexes: ClassVar = [
            models.Index(fields=["overlay", "created_at"], name="fss_overlay_created_idx"),
            models.Index(fields=["recipe_sha", "created_at"], name="fss_recipe_created_idx"),
        ]

    def __str__(self) -> str:
        agg = "None" if self.aggregate is None else f"{self.aggregate:.3f}"
        return f"factory-score<{self.pk}:{self.verdict} agg={agg} recipe={self.recipe_sha[:8]}>"

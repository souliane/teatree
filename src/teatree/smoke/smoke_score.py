"""The 0 to 100 score of one smoke run: five parts, weighted by the one recipe in the overlay setting.

Every weight, cap, threshold and the cost ceiling comes from ``smoke_score_recipe``; this module holds no number of
its own, so a changed recipe changes the score and its hash and nothing else.
"""

import hashlib
import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from statistics import median
from typing import Self

from teatree.core.overlay import OverlayConfig
from teatree.seam_default import overlay_settings as shipped

SUB_SCORES = ("checks", "efficiency", "stability", "autonomy", "delivery")
_DELIVERY_STEPS = ("mr_opened", "merged", "issue_closed")
_SETTING = "smoke_score_recipe"
_TOP = 100


def _number(raw: Mapping[str, object], key: str) -> float:
    value = raw[key]
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise TypeError(key)
    return float(value)


def _numbers(raw: Mapping[str, object], key: str, names: Sequence[str]) -> dict[str, float]:
    nested = raw[key]
    if not isinstance(nested, Mapping):
        raise TypeError(key)
    return {name: _number(nested, name) for name in names}


class Verdict(StrEnum):
    GREEN = "green"
    AMBER = "amber"
    RED = "red"


@dataclass(frozen=True, slots=True)
class Recipe:
    weights: Mapping[str, float]
    delivery: Mapping[str, float]
    stability_cap: int
    autonomy_cap: int
    baseline_runs: int
    green: int
    amber: int
    cost_ceiling_usd: float
    sha: str

    @classmethod
    def from_setting(cls, raw: Mapping[str, object]) -> Self:
        try:
            recipe = cls(
                weights=_numbers(raw, "weights", SUB_SCORES),
                delivery=_numbers(raw, "delivery", _DELIVERY_STEPS),
                stability_cap=int(_number(raw, "stability_cap")),
                autonomy_cap=int(_number(raw, "autonomy_cap")),
                baseline_runs=int(_number(raw, "baseline_runs")),
                green=int(_number(raw, "green")),
                amber=int(_number(raw, "amber")),
                cost_ceiling_usd=_number(raw, "cost_ceiling_usd"),
                sha=hashlib.sha256(json.dumps(raw, sort_keys=True).encode()).hexdigest(),
            )
        except (KeyError, TypeError, ValueError) as exc:
            msg = f"{_SETTING} is missing or misnames a value: {exc!r}"
            raise ValueError(msg) from exc
        recipe.refuse_what_does_not_add_up()
        return recipe

    @classmethod
    def of(cls, config: OverlayConfig) -> Self:
        return cls.from_setting(getattr(config, _SETTING, shipped.SMOKE_SCORE_RECIPE))

    def refuse_what_does_not_add_up(self) -> None:
        problems = [
            problem
            for wrong, problem in (
                (not math.isclose(sum(self.weights.values()), 1), "the five weights do not add up to 1"),
                (not math.isclose(sum(self.delivery.values()), 1), "the delivery steps do not add up to 1"),
                (not 0 <= self.amber <= self.green <= _TOP, f"the thresholds are not 0 <= amber <= green <= {_TOP}"),
                (min(self.stability_cap, self.autonomy_cap, self.baseline_runs) < 1, "a cap is below 1"),
            )
            if wrong
        ]
        if problems:
            msg = f"{_SETTING}: {'; '.join(problems)}"
            raise ValueError(msg)

    def verdict(self, score: int) -> Verdict:
        if score >= self.green:
            return Verdict.GREEN
        return Verdict.AMBER if score >= self.amber else Verdict.RED


@dataclass(frozen=True, slots=True)
class RunFacts:
    worked: int
    failed: int
    blocked: int
    not_testable: int
    cost_usd: float
    elapsed_hours: float
    failed_tasks: int
    backward: int
    repeated: int
    stranded: int
    human_touches: int
    mr_opened: bool
    merged: bool
    issue_closed: bool
    cost_estimated_share: float = 0.0
    tokens: int = 0

    @property
    def tested(self) -> int:
        return self.worked + self.failed + self.blocked


@dataclass(frozen=True, slots=True)
class Baseline:
    cost_usd: float | None
    hours: float | None


@dataclass(frozen=True, slots=True)
class SmokeScore:
    score: int
    verdict: Verdict
    parts: Mapping[str, float]
    coverage: float
    no_baseline: bool
    over_cost_ceiling: bool
    recipe_sha: str


def median_baseline(newest_first: Sequence[tuple[float, float]], recipe: Recipe) -> Baseline:
    """The median cost and hours of the last runs the recipe counts; nothing to compare with before the first."""
    counted = newest_first[: recipe.baseline_runs]
    if not counted:
        return Baseline(None, None)
    return Baseline(median(cost for cost, _ in counted), median(hours for _, hours in counted))


def _against(base: float | None, spent: float) -> float:
    return 1.0 if base is None or spent <= 0 else min(1.0, base / spent)


def _left(count: int, cap: int) -> float:
    return max(0.0, 1 - count / cap)


def score_run(facts: RunFacts, baseline: Baseline, recipe: Recipe) -> SmokeScore:
    total = facts.tested + facts.not_testable
    parts = {
        "checks": facts.worked / facts.tested if facts.tested else 0.0,
        "efficiency": (_against(baseline.cost_usd, facts.cost_usd) + _against(baseline.hours, facts.elapsed_hours)) / 2,
        "stability": _left(facts.failed_tasks + facts.backward + facts.repeated + facts.stranded, recipe.stability_cap),
        "autonomy": _left(facts.human_touches, recipe.autonomy_cap),
        "delivery": sum(recipe.delivery[step] for step in _DELIVERY_STEPS if getattr(facts, step)),
    }
    score = round(_TOP * sum(recipe.weights[name] * parts[name] for name in SUB_SCORES))
    return SmokeScore(
        score=score,
        verdict=recipe.verdict(score),
        parts=parts,
        coverage=facts.tested / total if total else 0.0,
        no_baseline=baseline.cost_usd is None and baseline.hours is None,
        over_cost_ceiling=facts.cost_usd > recipe.cost_ceiling_usd,
        recipe_sha=recipe.sha,
    )

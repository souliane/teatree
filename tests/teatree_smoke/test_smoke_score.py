"""The smoke score is one pure function of a run's facts, the baseline and the one recipe setting."""

import ast
from dataclasses import replace

import pytest

from teatree.seam_default import overlay_settings as shipped
from teatree.smoke.smoke_score import SUB_SCORES, Baseline, Recipe, RunFacts, Verdict, median_baseline, score_run
from tests._factory_owned import SRC_ROOT

_SRC = SRC_ROOT / "smoke"
_RECIPE = Recipe.from_setting(shipped.SMOKE_SCORE_RECIPE)
_CLEAN = RunFacts(
    worked=40,
    failed=0,
    blocked=0,
    not_testable=8,
    cost_usd=4.0,
    elapsed_hours=2.0,
    failed_tasks=0,
    backward=0,
    repeated=0,
    stranded=0,
    human_touches=0,
    mr_opened=True,
    merged=True,
    issue_closed=True,
)
_SAME = Baseline(cost_usd=4.0, hours=2.0)


def test_a_clean_run_at_its_baseline_scores_100_and_is_green() -> None:
    scored = score_run(_CLEAN, _SAME, _RECIPE)

    assert scored.score == 100
    assert scored.verdict is Verdict.GREEN
    assert scored.parts == dict.fromkeys(SUB_SCORES, 1.0)
    assert not scored.no_baseline
    assert not scored.over_cost_ceiling


def test_checks_ignore_the_not_testable_rows_and_report_them_as_coverage() -> None:
    scored = score_run(replace(_CLEAN, worked=30, failed=6, blocked=4), _SAME, _RECIPE)

    assert scored.parts["checks"] == pytest.approx(0.75)
    assert scored.coverage == pytest.approx(40 / 48)
    assert scored.score == 90


def test_a_run_with_no_testable_check_scores_nothing_for_checks() -> None:
    scored = score_run(replace(_CLEAN, worked=0, not_testable=48), _SAME, _RECIPE)

    assert scored.parts["checks"] == pytest.approx(0.0)
    assert scored.coverage == pytest.approx(0.0)
    assert scored.score == 60


@pytest.mark.parametrize(
    ("cost", "hours", "efficiency"),
    [(8.0, 2.0, 0.75), (4.0, 8.0, 0.625), (16.0, 4.0, 0.375), (1.0, 0.5, 1.0), (0.0, 0.0, 1.0)],
)
def test_efficiency_is_half_cost_and_half_hours_against_the_baseline(
    cost: float, hours: float, efficiency: float
) -> None:
    scored = score_run(replace(_CLEAN, cost_usd=cost, elapsed_hours=hours), _SAME, _RECIPE)

    assert scored.parts["efficiency"] == pytest.approx(efficiency)


def test_the_first_run_has_full_efficiency_and_says_it_has_no_baseline() -> None:
    scored = score_run(replace(_CLEAN, cost_usd=90.0, elapsed_hours=30.0), Baseline(None, None), _RECIPE)

    assert scored.parts["efficiency"] == pytest.approx(1.0)
    assert scored.no_baseline


def test_stability_loses_a_tenth_per_failed_backward_repeated_or_stranded_and_stops_at_zero() -> None:
    four = score_run(replace(_CLEAN, failed_tasks=1, backward=1, repeated=1, stranded=1), _SAME, _RECIPE)
    many = score_run(replace(_CLEAN, failed_tasks=30), _SAME, _RECIPE)

    assert four.parts["stability"] == pytest.approx(0.6)
    assert many.parts["stability"] == pytest.approx(0.0)


def test_autonomy_loses_a_fifth_per_human_touch_and_stops_at_zero() -> None:
    assert score_run(replace(_CLEAN, human_touches=2), _SAME, _RECIPE).parts["autonomy"] == pytest.approx(0.6)
    assert score_run(replace(_CLEAN, human_touches=9), _SAME, _RECIPE).parts["autonomy"] == pytest.approx(0.0)


@pytest.mark.parametrize(
    ("reached", "delivery"),
    [((), 0.0), (("mr_opened",), 0.4), (("mr_opened", "merged"), 0.8), (("mr_opened", "merged", "issue_closed"), 1.0)],
)
def test_delivery_adds_the_merge_request_the_merge_and_the_closed_issue(
    reached: tuple[str, ...], delivery: float
) -> None:
    steps = {step: step in reached for step in ("mr_opened", "merged", "issue_closed")}

    assert score_run(replace(_CLEAN, **steps), _SAME, _RECIPE).parts["delivery"] == pytest.approx(delivery)


@pytest.mark.parametrize(("worked", "verdict"), [(34, Verdict.GREEN), (20, Verdict.AMBER), (4, Verdict.RED)])
def test_the_verdict_follows_the_two_thresholds_of_the_recipe(worked: int, verdict: Verdict) -> None:
    scored = score_run(replace(_CLEAN, worked=worked, failed=40 - worked), _SAME, _RECIPE)

    assert scored.verdict is verdict


def test_a_run_above_the_cost_ceiling_is_flagged_whatever_its_score() -> None:
    scored = score_run(replace(_CLEAN, cost_usd=_RECIPE.cost_ceiling_usd + 0.01), _SAME, _RECIPE)

    assert scored.over_cost_ceiling


def test_the_baseline_is_the_median_of_the_last_runs_the_recipe_counts() -> None:
    newest_first = [(float(cost), float(cost) / 2) for cost in range(1, 14)]

    assert median_baseline(newest_first, _RECIPE) == Baseline(cost_usd=5.5, hours=2.75)
    assert median_baseline([], _RECIPE) == Baseline(None, None)


def test_a_changed_weight_changes_the_score_and_the_recipe_hash() -> None:
    heavier = Recipe.from_setting(
        shipped.SMOKE_SCORE_RECIPE
        | {"weights": {"checks": 0.8, "efficiency": 0.05, "stability": 0.05, "autonomy": 0.05, "delivery": 0.05}}
    )
    half = replace(_CLEAN, worked=20, failed=20)

    assert score_run(half, _SAME, heavier).score == 60
    assert score_run(half, _SAME, _RECIPE).score == 80
    assert heavier.sha != _RECIPE.sha


@pytest.mark.parametrize(
    "broken",
    [
        {"weights": {"checks": 0.5, "efficiency": 0.15, "stability": 0.15, "autonomy": 0.15, "delivery": 0.15}},
        {"weights": {"checks": 1.0}},
        {"delivery": {"mr_opened": 0.4, "merged": 0.4, "issue_closed": 0.4}},
        {"green": 60},
        {"stability_cap": 0},
    ],
)
def test_a_recipe_that_does_not_add_up_is_refused(broken: dict[str, object]) -> None:
    with pytest.raises(ValueError, match="smoke_score_recipe"):
        Recipe.from_setting(shipped.SMOKE_SCORE_RECIPE | broken)


def test_the_shipped_recipe_carries_the_designed_weights_and_thresholds() -> None:
    assert _RECIPE.weights == {
        "checks": 0.40,
        "efficiency": 0.15,
        "stability": 0.15,
        "autonomy": 0.15,
        "delivery": 0.15,
    }
    assert (_RECIPE.green, _RECIPE.amber, _RECIPE.stability_cap, _RECIPE.autonomy_cap) == (85, 65, 10, 5)


def test_no_other_module_of_the_overlay_writes_a_score_weight_or_threshold() -> None:
    names = set(shipped.SMOKE_SCORE_RECIPE) | set(SUB_SCORES)
    second_homes = [
        path.name
        for path in _SRC.rglob("smoke_*.py")
        if path.name != "smoke_score.py"
        for node in ast.walk(ast.parse(path.read_text("utf-8")))
        if isinstance(node, ast.Dict)
        and {key.value for key in node.keys if isinstance(key, ast.Constant)} & names
        and any(isinstance(value, ast.Constant) and isinstance(value.value, int | float) for value in node.values)
    ]

    assert second_homes == []

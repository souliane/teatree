"""``t3 eval set-baseline`` — derive the file-backed ``baseline`` preset from a matrix run.

Reads a matrix payload and writes ``evals/presets/baseline.yaml``: for each
currently-discovered scenario, the CHEAPEST tier (cheap < balanced < frontier)
whose matrix cell passed. A scenario that failed at every tier gets NO entry (a
warning, never a guess) and a scenario no longer discovered is pruned. The whole
file is regenerated from the matrix — never merged with the prior contents — so
the output is always exactly what the input run proves.

The input matrix comes from either producer, both emitting the same JSON shape:

*   ``t3 eval ladder --format json`` — the CHEAP producer. Escalates each
    scenario cheapest-first and measures a higher rung only after all lower
    rungs failed, so the derivation is loss-free while paying a fraction of
    the full matrix. A never-reached tier is an ABSENT (null) cell, which the
    cheapest-passing derivation below already treats as "not passing there".
*   ``t3 eval run --models <tiers> --format json`` / ``t3 eval benchmark
    --format json`` — the FULL matrix (every model on every scenario), for when
    every cell should be measured.

Columns naming retired models cannot establish a current tier. The command keeps
the existing baseline when every passing column is stale or no current scenario
and model have a measured trial.
"""

from collections import Counter
from pathlib import Path

import typer
import yaml

from teatree.agents.model_tiering import tier_models
from teatree.core.cost import tier_rank
from teatree.eval.discovery import discover_specs
from teatree.eval.matrix_payload import MatrixPayloadError, load_matrix_payload
from teatree.eval.presets import BASELINE_HEADER, BASELINE_PRESET_PATH
from teatree.utils.django_bootstrap import ensure_django

_FRONTIER_TIER = "frontier"

_REGENERATE_HINT = (
    "Regenerate the matrix against the current tier models: "
    "`t3 eval ladder --format json > matrix.json`, then re-run `t3 eval set-baseline --from matrix.json`."
)


def set_baseline(
    from_matrix: Path = typer.Option(
        ...,
        "--from",
        exists=True,
        readable=True,
        help=(
            "Matrix JSON to derive the baseline from — the output of `t3 eval ladder --format json` "
            "(the cheap escalation-ladder producer) or a full matrix from "
            "`t3 eval run --models <tier models> --format json` / `t3 eval benchmark --format json`."
        ),
    ),
    allow_frontier: bool = typer.Option(  # noqa: FBT001 — typer boolean flag, not a positional bool foot-gun.
        False,
        "--allow-frontier",
        help=(
            "Permit assigning the frontier tier to a scenario that only passed there. "
            "Without this, such a scenario aborts the write (exit 2) rather than silently "
            "pinning the most expensive tier. When passed, the scenario is ALSO recorded "
            "under frontier_ok in the same file."
        ),
    ),
    out: Path | None = typer.Option(
        None,
        "--out",
        help="Baseline file to write (default: evals/presets/baseline.yaml).",
        show_default=False,
    ),
) -> None:
    """Regenerate the ``baseline`` preset file from a model-matrix JSON run.

    For each scenario in *from_matrix* that is still discovered, picks the
    cheapest tier whose cell passed (not skipped, not errored). A scenario
    failing every tier is skipped with a warning — never guessed. A scenario in
    the matrix that is no longer discovered (renamed/removed) is pruned. A
    column naming a model outside the shipped tier models is warned about and
    dropped, so a matrix from before a tier bump still yields the pins its
    current columns prove. Output is deterministic: scenario keys sorted,
    ``frontier_ok`` sorted.
    """
    ensure_django()
    # Resolved here, not as the Option default: an absolute __file__-derived
    # default renders per-environment and breaks the docs-drift gate.
    target = out if out is not None else BASELINE_PRESET_PATH
    try:
        payload = load_matrix_payload(from_matrix)
    except MatrixPayloadError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=2) from None
    discovered = {spec.name for spec in discover_specs()}
    tier_by_model = _tier_by_model()
    scenario_tiers: dict[str, str] = {}
    frontier_ok: set[str] = set()
    measured_scenarios: set[str] = set()
    stale_columns: Counter[str] = Counter()
    for entry in payload.scenarios:
        if entry.name not in discovered:
            continue
        graded = {model: cell for model, cell in entry.results.items() if cell is not None and cell.measured}
        if graded.keys() & tier_by_model.keys():
            measured_scenarios.add(entry.name)
        passing = [model for model, cell in graded.items() if cell.passed]
        stale_columns.update(model for model in passing if model not in tier_by_model)
        tier = _cheapest_passing_tier(passing, tier_by_model)
        if tier is None:
            continue
        if tier == _FRONTIER_TIER:
            if not allow_frontier:
                typer.echo(
                    f"scenario {entry.name!r} only passed at the frontier tier; pass --allow-frontier to "
                    "record it (it will also be listed under frontier_ok).",
                    err=True,
                )
                raise typer.Exit(code=2)
            frontier_ok.add(entry.name)
        scenario_tiers[entry.name] = tier
    for column, affected in sorted(stale_columns.items()):
        typer.echo(
            f"WARNING matrix column {column!r} is not one of the shipped tier models "
            f"({sorted(tier_by_model)}) — its passing cells are ignored on {affected} scenario(s). "
            f"{_REGENERATE_HINT}",
            err=True,
        )
    _check_measurements(discovered, measured_scenarios, scenario_tiers, stale_columns)
    _write_baseline(target, scenario_tiers, frontier_ok)
    typer.echo(f"wrote {len(scenario_tiers)} scenario tier(s) to {target}")


def _check_measurements(
    discovered: set[str], measured: set[str], tiers: dict[str, str], stale_columns: Counter[str]
) -> None:
    for name in sorted(measured - tiers.keys()):
        typer.echo(f"WARNING {name}: no measured tier passed — no baseline entry written", err=True)
    for name in sorted(discovered - measured):
        typer.echo(f"WARNING {name}: no current tier measured — no baseline entry written", err=True)
    if stale_columns and not tiers:
        reason = "every passing matrix column is stale"
    elif not measured:
        reason = "no current scenario has a measured trial"
    else:
        return
    typer.echo(f"Baseline preserved: {reason}. {_REGENERATE_HINT}", err=True)
    raise typer.Exit(code=2)


def _tier_by_model() -> dict[str, str]:
    models = tier_models()
    tier_by_model = {model: tier for tier, model in sorted(models.items(), key=lambda entry: tier_rank(entry[0]))}
    for tier in ("cheap", "frontier", "balanced"):
        if model := models.get(tier):
            tier_by_model[model] = tier
    return tier_by_model


def _cheapest_passing_tier(passing_models: list[str], tier_by_model: dict[str, str]) -> str | None:
    """The cheapest tier whose cell PASSED, or ``None`` if no CURRENT tier model passed.

    A column outside the current tier catalog is dropped: it carries no evidence
    about any tier model shipped today. Dropping a candidate can only raise the
    derived tier or remove the pin, never cheapen it below a measured pass.
    """
    known = [model for model in passing_models if model in tier_by_model]
    if not known:
        return None
    return tier_by_model[min(known, key=lambda model: tier_rank(tier_by_model[model]))]


def _write_baseline(path: Path, scenario_tiers: dict[str, str], frontier_ok: set[str]) -> None:
    payload = {
        "scenarios": dict(sorted(scenario_tiers.items())),
        "frontier_ok": sorted(frontier_ok),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    body = yaml.safe_dump(payload, sort_keys=False, default_flow_style=False)
    path.write_text(f"{BASELINE_HEADER}\n{body}", encoding="utf-8")

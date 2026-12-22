"""Dispatch a resolved ``t3 eval run`` to its lane (matrix / pass@k / single-trial).

Held apart from :mod:`teatree.cli.eval.app` (which is at its module-LOC cap) so
the command body stays the typer surface + argument resolution while this owns the
final fan-out: once the specs and every flag are resolved, pick the right lane —
the ``--models`` comparison matrix, the ``--trials k`` pass@k sweep, or the
single-trial path (the only one that carries the ``--escalate-on-fail`` config).
The flag bundle is a frozen dataclass so the three lane calls read one resolved
value set rather than ~15 positional kwargs threaded through the command body.
"""

import dataclasses
from pathlib import Path

import typer
from claude_agent_sdk.types import EffortLevel

from teatree.cli.eval.escalate import EscalationConfig
from teatree.cli.eval.multi_trial import run_model_matrix_lane, run_pass_at_k_lane
from teatree.cli.eval.run_modes import DEFAULT_COST_REGRESSION_TOLERANCE, park_credit_exhaustion, with_model
from teatree.cli.eval.single_trial import SingleTrialGates, VerdictReuse, run_single_trial
from teatree.eval.model_resolution import resolve_spec_model
from teatree.eval.models import DEFAULT_JUDGE_BUDGET, EvalSpec
from teatree.eval.presets import Preset, resolve_preset_model, resolve_preset_tier
from teatree.eval.report import JudgeGrader
from teatree.eval.verdict_cache import VerdictLedger, VerdictRunConfig, partition


def _resolve_per_scenario_model(spec: EvalSpec, *, preset: Preset | None) -> EvalSpec:
    """Carry the resolved concrete model id on *spec* for the per-tier lanes.

    The default single-trial and pass@k lanes run each scenario at its own
    tier/phase, so the model is resolved here — before the runner — so every
    consumer (runner, ledger label, report) sees a concrete model id. With no
    *preset*, that is :func:`resolve_eval_model` unchanged; with a *preset*
    active, resolution goes through the preset composition layer
    (:func:`resolve_preset_model`) instead. The matrix / ``--model`` lanes set
    the model upstream (``with_model``), so they never reach this path.
    """
    if preset is not None:
        return dataclasses.replace(
            with_model(spec, resolve_preset_model(spec, preset)), resolved_tier=resolve_preset_tier(spec, preset)
        )
    return resolve_spec_model(spec)


@dataclasses.dataclass(frozen=True)
class ResolvedRun:
    """Every resolved ``t3 eval run`` value the lane dispatch consumes.

    Built once in the command body from the validated CLI arguments, then handed to
    :func:`dispatch_resolved_run`, which selects the lane. Keeping the bundle frozen
    means the three lane calls share one immutable resolved set.
    """

    backend: str
    max_turns: int | None
    transcript_dir: Path | None
    require_executed: bool
    max_budget_usd: float
    effort: EffortLevel
    parallel: int
    output_format: str
    judge: bool
    transcript_html: Path | None
    summary_md: Path | None
    summary_json: Path | None
    trials: int
    require: str
    models: str | None
    persist: bool
    baseline: bool
    gate_regressions: bool
    gate_cost_regression: bool
    cost_regression_tolerance: float = DEFAULT_COST_REGRESSION_TOLERANCE
    gate_cost_bounds: bool = False
    #: ``--model`` — force the WHOLE suite onto this one model (single-trial),
    #: overriding every scenario's tier/phase. ``None`` leaves per-scenario
    #: resolution intact.
    model_override: str | None = None
    #: ``--benchmark`` — write the self-contained matrix HTML dashboard here (the
    #: matrix lane is selected by ``models`` being the resolved tier set).
    benchmark_html: Path | None = None
    #: ``--preset`` — apply a model-tier PRESET at the per-scenario seam instead
    #: of the default ``resolve_eval_model``. Mutually exclusive with ``--model``/
    #: ``--models``/``--benchmark`` (enforced at CLI argument resolution), so it
    #: only ever reaches the pass@k / single-trial per-scenario lanes below.
    preset: Preset | None = None
    verdict_cache: Path | None = None
    judge_budget: int = DEFAULT_JUDGE_BUDGET


def dispatch_resolved_run(
    specs: list[EvalSpec],
    run: ResolvedRun,
    *,
    grader: JudgeGrader | None,
    escalation: EscalationConfig | None,
) -> None:
    with park_credit_exhaustion():
        _dispatch_resolved_run(specs, run, grader=grader, escalation=escalation)


def _dispatch_resolved_run(
    specs: list[EvalSpec],
    run: ResolvedRun,
    *,
    grader: JudgeGrader | None,
    escalation: EscalationConfig | None,
) -> None:
    """Fan the resolved run out to its lane.

    ``--models`` → the model-comparison matrix; ``--trials k>1`` → the pass@k
    sweep; otherwise the single-trial path (the only lane that carries the
    ``--escalate-on-fail`` config — the matrix/pass@k lanes already aggregate
    across trials).
    """
    if run.models is not None:
        run_model_matrix_lane(
            specs,
            backend=run.backend,
            models=run.models,
            max_turns=run.max_turns,
            trials=run.trials,
            require=run.require,
            output_format=run.output_format,
            persist=run.persist,
            baseline=run.baseline,
            gate_regressions=run.gate_regressions,
            gate_cost_regression=run.gate_cost_regression,
            cost_regression_tolerance=run.cost_regression_tolerance,
            gate_cost_bounds=run.gate_cost_bounds,
            grader=grader,
            require_executed=run.require_executed,
            max_budget_usd=run.max_budget_usd,
            effort=run.effort,
            html_out=run.benchmark_html,
        )
        return
    if run.model_override is not None:
        # --model forces the whole suite onto one model: a single-trial metered
        # pass with every spec's model replaced. No pass@k, no escalation.
        run_single_trial(
            [with_model(spec, run.model_override) for spec in specs],
            backend=run.backend,
            max_turns=run.max_turns,
            transcript_dir=run.transcript_dir,
            require_executed=run.require_executed,
            max_budget_usd=run.max_budget_usd,
            effort=run.effort,
            parallel=run.parallel,
            output_format=run.output_format,
            grader=grader,
            judge=run.judge,
            transcript_html=run.transcript_html,
            summary_md=run.summary_md,
            summary_json=run.summary_json,
            gates=SingleTrialGates(
                persist=run.persist,
                baseline=run.baseline,
                gate_regressions=run.gate_regressions,
                gate_cost_regression=run.gate_cost_regression,
                cost_regression_tolerance=run.cost_regression_tolerance,
                gate_cost_bounds=run.gate_cost_bounds,
            ),
            escalation=None,
        )
        return
    # The remaining lanes (pass@k, single-trial) run each scenario at its OWN
    # tier/phase (or its preset entry) — resolve each to a concrete model id
    # here, the single seam.
    specs = [_resolve_per_scenario_model(spec, preset=run.preset) for spec in specs]
    if run.trials > 1:
        run_pass_at_k_lane(
            specs,
            backend=run.backend,
            max_turns=run.max_turns,
            trials=run.trials,
            require=run.require,
            output_format=run.output_format,
            persist=run.persist,
            baseline=run.baseline,
            gate_regressions=run.gate_regressions,
            gate_cost_regression=run.gate_cost_regression,
            cost_regression_tolerance=run.cost_regression_tolerance,
            gate_cost_bounds=run.gate_cost_bounds,
            grader=grader,
            require_executed=run.require_executed,
            max_budget_usd=run.max_budget_usd,
            effort=run.effort,
            transcript_html=run.transcript_html,
            summary_md=run.summary_md,
            summary_json=run.summary_json,
        )
        return
    reuse = VerdictReuse([], [], {})
    if run.verdict_cache is not None:
        ledger = VerdictLedger.load(run.verdict_cache)
        config = VerdictRunConfig(
            backend=run.backend,
            effort=run.effort,
            max_turns=run.max_turns,
            max_budget_usd=run.max_budget_usd,
            judge=run.judge,
            judge_budget=run.judge_budget,
        )
        selected_specs = specs
        specs, cached, content_keys = partition(specs, ledger, config)
        cached_names = {item.name for item in cached}
        reuse = VerdictReuse(cached, [spec for spec in selected_specs if spec.name in cached_names], content_keys)
        typer.echo(
            f"verdict cache: {len(cached)} cached, {len(specs)} to run",
            err=run.output_format in {"json", "html"},
        )
    run_single_trial(
        specs,
        reuse=reuse,
        backend=run.backend,
        max_turns=run.max_turns,
        transcript_dir=run.transcript_dir,
        require_executed=run.require_executed,
        max_budget_usd=run.max_budget_usd,
        effort=run.effort,
        parallel=run.parallel,
        output_format=run.output_format,
        grader=grader,
        judge=run.judge,
        transcript_html=run.transcript_html,
        summary_md=run.summary_md,
        summary_json=run.summary_json,
        gates=SingleTrialGates(
            persist=run.persist,
            baseline=run.baseline,
            gate_regressions=run.gate_regressions,
            gate_cost_regression=run.gate_cost_regression,
            cost_regression_tolerance=run.cost_regression_tolerance,
            gate_cost_bounds=run.gate_cost_bounds,
        ),
        escalation=escalation,
    )

"""Small argument-validation helpers for the ``t3 eval run`` command body.

Held apart from :mod:`teatree.cli.eval.app` (which is at its module-LOC cap) so
the command body stays thin: each resolves one CLI argument to its validated
domain value, or exits 2 (usage error) naming the valid choices.
"""

import dataclasses
import os
from collections.abc import Callable, Sequence
from html import escape
from pathlib import Path

import typer
from claude_agent_sdk.types import EffortLevel

from teatree.agents.model_tiering import resolve_tier
from teatree.cli.eval.escalate import EscalationConfig
from teatree.config.setting_registries import AGENT_HARNESS_PROVIDER_ENV
from teatree.eval.agent_sandbox_route import pinned_credential
from teatree.eval.artifact_redaction import write_artifact
from teatree.eval.backends import API_BACKEND, FRESH_CLAUDE_BACKENDS, FRESH_RUN_BACKENDS, UNMETERED_FRESH_BACKENDS
from teatree.eval.discovery import discover_specs, find_spec
from teatree.eval.model_variant import EFFORT_LEVELS, ModelVariantError, parse_model_variant
from teatree.eval.models import CachedPass, EvalSpec
from teatree.eval.pass_at_k import PassAtKResult
from teatree.eval.pass_at_k_html import render_pass_at_k_html
from teatree.eval.presets import Preset, PresetError, resolve_preset
from teatree.eval.report import ScenarioResult, render_html
from teatree.eval.summary_json import SummaryCacheData, write_summary_json
from teatree.eval.summary_markdown import render_summary_markdown

#: The tiers the ``--benchmark`` matrix compares, strongest → cheapest, so the
#: matrix columns read in capability order. Resolved to concrete models through
#: the single tier_models() constant at run time — so the benchmark adopts a new
#: model the instant tier_models() (or [agent.tier_models]) changes, no flag edit.
BENCHMARK_TIERS: tuple[str, ...] = ("frontier", "balanced", "cheap")

#: The ``agent_harness_provider`` values ``t3 eval run --credential`` accepts — the two
#: Anthropic-authenticating providers. The other providers name non-Anthropic routers,
#: which the eval lane has no credential for.
EVAL_CREDENTIALS: tuple[str, ...] = ("subscription_oauth", "api_key")

#: The env tier ``--credential`` writes to pin the provider for this process.
PROVIDER_ENV_VAR = AGENT_HARNESS_PROVIDER_ENV


def _benchmark_models() -> str:
    """The comma-joined ``--models`` list for ``--benchmark``: each tier's model.

    Resolves :data:`BENCHMARK_TIERS` through :func:`resolve_tier` so the benchmark
    runs every scenario against the concrete model behind each of the three
    tiers, once per distinct model. The single source of truth (``tier_models()`` /
    ``[agent.tier_models]``) decides the models — adopting a new one needs no
    benchmark-flag edit.
    """
    return ",".join(dict.fromkeys(resolve_tier(tier) for tier in BENCHMARK_TIERS))


@dataclasses.dataclass(frozen=True)
class BenchmarkSelection:
    """The model-lane selection resolved from ``--benchmark``/``--model``/``--models``/``--preset``.

    Exactly one of the four (or none) may be active. ``models`` is the resolved
    comma-list for the matrix lane (the benchmark expands to the three tier
    models); ``model_override`` forces the whole suite onto one model;
    ``benchmark_html`` is the HTML artifact path the benchmark renders;
    ``preset`` is the resolved model-tier preset applied at the per-scenario seam.
    """

    models: str | None
    model_override: str | None
    benchmark_html: Path | None
    preset: Preset | None = None

    def resolve_backend_and_metering(self, backend: str, *, benchmark: bool, trials: int) -> tuple[str, bool]:
        if benchmark or self.model_override is not None or self.preset is not None:
            backend = backend if backend in FRESH_RUN_BACKENDS else API_BACKEND
        metered = (
            backend in FRESH_CLAUDE_BACKENDS
            or trials > 1
            or self.models is not None
            or self.model_override is not None
            or self.preset is not None
        )
        return backend, metered


def resolve_benchmark_selection(
    *, benchmark: bool, model: str | None, models: str | None, preset: str | None, html_out: Path | None
) -> BenchmarkSelection:
    """Validate ``--benchmark``/``--model``/``--models``/``--preset`` are mutually exclusive, then resolve.

    ``--benchmark`` expands to the three tier models (the matrix lane) and renders
    the HTML dashboard at *html_out*. ``--model`` forces the whole suite onto one
    model. ``--models`` is the explicit matrix list (unchanged). ``--preset``
    resolves a named model-tier preset (``cheap``/``frontier``/``baseline``),
    applied per-scenario downstream. At most one may be set; combining any two is
    a usage error (exit 2); an unknown ``--preset`` name is also exit 2.
    """
    active = [
        name
        for name, on in (
            ("--benchmark", benchmark),
            ("--model", model is not None),
            ("--models", models is not None),
            ("--preset", preset is not None),
        )
        if on
    ]
    if len(active) > 1:
        typer.echo(f"{' and '.join(active)} are mutually exclusive; pass at most one.", err=True)
        raise typer.Exit(code=2)
    if benchmark:
        return BenchmarkSelection(models=_benchmark_models(), model_override=None, benchmark_html=html_out)
    if preset is not None:
        try:
            resolved_preset = resolve_preset(preset)
        except PresetError as exc:
            typer.echo(str(exc), err=True)
            raise typer.Exit(code=2) from None
        return BenchmarkSelection(models=None, model_override=None, benchmark_html=None, preset=resolved_preset)
    if model is not None:
        try:
            parse_model_variant(model)
        except ModelVariantError as exc:
            typer.echo(str(exc), err=True)
            raise typer.Exit(code=2) from None
    return BenchmarkSelection(models=models, model_override=model, benchmark_html=None)


def require_spec(name: str) -> EvalSpec:
    """Resolve a scenario by *name*, or exit 2 listing the available scenarios."""
    spec = find_spec(name)
    if spec is None:
        typer.echo(f"unknown scenario: {name!r}", err=True)
        available = ", ".join(s.name for s in discover_specs()) or "(none)"
        typer.echo(f"available scenarios: {available}", err=True)
        raise typer.Exit(code=2)
    return spec


def require_effort(effort: str) -> EffortLevel:
    """Validate ``--effort`` against the known levels, or exit 2 listing them."""
    if effort not in EFFORT_LEVELS:
        typer.echo(f"unknown --effort {effort!r}; known levels: {', '.join(EFFORT_LEVELS)}", err=True)
        raise typer.Exit(code=2)
    return effort


def apply_credential_override(credential: str | None) -> None:
    """Pin THIS run's eval credential by overriding ``agent_harness_provider`` in-process.

    The eval lane's credential is ``agent_harness_provider``'s call, so a per-run
    override is that setting's documented env tier (``T3_AGENT_HARNESS_PROVIDER``) set
    for this process only — an operator on an OAuth loop still gets a one-off metered
    eval without mutating stored config. The value need not be forwarded into the eval
    container: the host resolves and exports the chosen credential, and the container
    reads the kind back off the one forwarded credential var.

    The accepted values are the two ``claude_sdk``-valid providers, because that is the
    harness the fresh-run eval lane drives. ``AgentHarnessProvider.valid_for`` makes
    provider validity harness-DEPENDENT, so this pin is scoped to the eval CLI process
    and is deliberately not a general way to set the setting.
    """
    credential = pinned_credential(credential)
    if credential is None:
        return
    if credential not in EVAL_CREDENTIALS:
        typer.echo(f"unknown --credential {credential!r}; use one of {', '.join(EVAL_CREDENTIALS)}", err=True)
        raise typer.Exit(code=2)
    os.environ[PROVIDER_ENV_VAR] = credential


def require_api_backend_for_fresh_run(*, backend: str, trials: int, models: str | None) -> None:
    """Reject fresh-run-only shapes unless the caller opts into a fresh Claude backend."""
    if trials == 1 and models is None:
        return
    if backend in FRESH_CLAUDE_BACKENDS:
        return
    choices = " or ".join(f"--backend {b}" for b in FRESH_CLAUDE_BACKENDS)
    typer.echo(
        f"--trials/--models require a fresh metered run; pass {choices} instead of --backend {backend!r}.",
        err=True,
    )
    raise typer.Exit(code=2)


def require_metering_backend_for_cost_bounds(*, backend: str, gate_cost_bounds: bool) -> None:
    """Refuse ``--gate-cost-bounds`` on a backend that produces no TRANSPORT-REPORTED bill.

    Every backend in :data:`~teatree.eval.backends.UNMETERED_FRESH_BACKENDS` drives the
    model through ``PydanticAiRunner``, whose ``total_cost_usd`` is ``None`` for any
    provider that surfaces no cost key — always the case for Anthropic. Its ``cost_usd``
    is instead derived from the run's token usage at list price, which is a DIFFERENT
    quantity from the one ``evals/cost_bounds.yaml``'s ceilings were calibrated against.
    Gating a bill-shaped ceiling on a list-price estimate reports a verdict neither
    number supports, so the pairing exits 2 here naming the backend.
    """
    if not gate_cost_bounds or backend not in UNMETERED_FRESH_BACKENDS:
        return
    typer.echo(
        f"--gate-cost-bounds needs a backend that reports its own metered bill, and --backend "
        f"{backend!r} does not: it drives the model through PydanticAiRunner, whose cost is derived "
        "from token usage at list price rather than billed by the transport. The committed ceilings "
        f"are calibrated against a reported bill. Run the gate on --backend {API_BACKEND}, or drop "
        "--gate-cost-bounds.",
        err=True,
    )
    raise typer.Exit(code=2)


def reject_multi_trial_with_model_override(*, model: str | None, trials: int) -> None:
    """Refuse ``--model`` with ``--trials>1``: the forced-model lane is single-trial only.

    ``dispatch_resolved_run`` routes a model override straight to the single-trial
    runner, so an accepted ``--trials``/``--require`` pair was silently dropped and
    the operator got one trial while believing they had paid for k.
    """
    if model is None or trials == 1:
        return
    typer.echo(
        "--model runs a single-trial pass on the forced model, so it cannot honour --trials/--require. "
        "Drop --trials, or use --models to aggregate across trials.",
        err=True,
    )
    raise typer.Exit(code=2)


def resolve_escalation(
    *, escalate_on_fail: bool, escalate_trials: int, trials: int, models: str | None
) -> EscalationConfig | None:
    """Validate ``--escalate-on-fail`` and return its config, or ``None`` when off.

    Escalation only makes sense on the single-trial lane (``--trials 1``, no
    ``--models``): the multi-trial and matrix shapes already aggregate across
    trials, so re-running their failures would double-count. A request to escalate
    a multi-trial/matrix run is a usage error (exit 2). ``escalate_trials`` must be
    ``>= 2`` — a single escalation trial is no escalation.
    """
    if not escalate_on_fail:
        return None
    if trials > 1 or models is not None:
        typer.echo(
            "--escalate-on-fail applies to the single-trial lane only; --trials>1 and --models "
            "already aggregate across trials. Drop --escalate-on-fail or drop --trials/--models.",
            err=True,
        )
        raise typer.Exit(code=2)
    if escalate_trials < 2:  # noqa: PLR2004 — one trial is no escalation; the single trial already ran it.
        typer.echo(
            f"--escalate-trials must be >= 2 (got {escalate_trials}); a single trial is no escalation.", err=True
        )
        raise typer.Exit(code=2)
    return EscalationConfig(escalate_trials=escalate_trials)


@dataclasses.dataclass(frozen=True)
class RunReportPaths:
    """The per-run report artifact output paths — each ``None`` when not requested.

    ``transcript_html`` is the private per-trial transcript; ``summary_md`` and
    ``summary_json`` are the sanitized, publish-safe dashboards. Grouped so the
    matrix-shape guard iterates the report flags rather than repeating one
    near-identical rejection per flag, and so both run shapes write them through
    one redacting path.
    """

    transcript_html: Path | None = None
    summary_md: Path | None = None
    summary_json: Path | None = None

    def matrix_incompatible(self) -> tuple[tuple[Path | None, str, str], ...]:
        """The report flags a ``--models`` matrix cannot render, with their message parts."""
        return (
            (self.transcript_html, "--transcript-html", "the per-TRIAL transcript report (a --trials run)"),
            (self.summary_md, "--summary-md", "the single-trial / --trials aggregate dashboard"),
            (self.summary_json, "--summary-json", "the single-trial / --trials per-scenario artifact"),
        )

    def write_single_trial(
        self,
        results: list[ScenarioResult],
        *,
        cached: list[CachedPass] | None = None,
        content_keys: dict[str, str] | None = None,
        backend: str = "",
    ) -> None:
        """Write the single-trial transcript HTML, sanitized summary markdown, and/or JSON.

        All are written from THIS run's results (no re-run) and BEFORE any guard/gate
        can exit, so a red run still drops each artifact. Each path being ``None`` is
        a no-op.
        """
        self._write(
            results,
            lambda: self.render_cached_html(results, cached or []),
            cached=cached or [],
            content_keys=content_keys or {},
            backend=backend,
        )

    def write_pass_at_k(self, results: list[PassAtKResult]) -> None:
        """Drop the per-trial transcript + sanitized dashboards BEFORE any guard/gate exits.

        Each is written from THIS run's in-memory results so a red lane still drops the
        diagnostic transcript AND the publish-safe summary/JSON the workflow uploads.
        """
        self._write(results, lambda: render_pass_at_k_html(results))

    def _write(
        self,
        results: Sequence[ScenarioResult] | Sequence[PassAtKResult],
        render_transcript: Callable[[], str],
        *,
        cached: list[CachedPass] | None = None,
        content_keys: dict[str, str] | None = None,
        backend: str = "",
    ) -> None:
        if self.transcript_html is not None:
            write_artifact(self.transcript_html, render_transcript())
        if self.summary_md is not None:
            write_artifact(self.summary_md, render_summary_markdown(results, cached=cached or []))
        if self.summary_json is not None:
            write_summary_json(
                results, self.summary_json, cache=SummaryCacheData(content_keys or {}, cached or [], backend)
            )

    @staticmethod
    def render_cached_html(results: list[ScenarioResult], cached: Sequence[CachedPass]) -> str:
        rendered = render_html(results)
        if not cached:
            return rendered
        items = "".join(
            f"<li>{escape(item.name)} (key {escape(item.content_key)}, from run {escape(item.run_url)})</li>"
            for item in cached
        )
        return rendered.replace("</body>", f"<section><h2>Cached passes</h2><ul>{items}</ul></section>\n</body>")


def reject_unsupported_run_output(
    *, output_format: str, reports: RunReportPaths, trials: int, models: str | None
) -> None:
    """Reject the report flags on the multi-trial/matrix shapes they don't support.

    ``--format html`` renders a SINGLE-trial ``list[ScenarioResult]`` and the
    ``reports`` flags render the single-trial or per-TRIAL results; a ``--models``
    matrix has neither, so each is a usage error there (and ``--format html`` is
    likewise rejected for ``--trials``). Exits 2 naming the fix rather than failing
    obscurely deeper in the run.
    """
    if output_format == "html" and (trials > 1 or models is not None):
        typer.echo("--format html is only supported for a single-trial run (not --trials/--models)", err=True)
        raise typer.Exit(code=2)
    if models is None:
        return
    for value, flag, description in reports.matrix_incompatible():
        if value is not None:
            typer.echo(
                f"{flag} is {description}; a --models matrix has none to render. Drop --models or drop {flag}.",
                err=True,
            )
            raise typer.Exit(code=2)


def reject_verdict_cache_options(
    path: Path | None,
    *,
    incompatible_lane: Sequence[bool] = (),
    history_gates: Sequence[bool] = (),
    reports: Sequence[Path | None] = (),
) -> None:
    if path is not None and (any(incompatible_lane) or any(history_gates)):
        typer.echo(
            "--verdict-cache requires a fresh single-trial run without --models/--model/--benchmark "
            "or history gates; transcript replay cannot reuse a passing verdict.",
            err=True,
        )
        raise typer.Exit(code=2)

    if path is not None and any(report is not None and report.resolve() == path.resolve() for report in reports):
        typer.echo("--verdict-cache must differ from every report path", err=True)
        raise typer.Exit(code=2)

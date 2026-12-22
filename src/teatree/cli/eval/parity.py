"""``t3 eval parity`` — grade the same scenarios on both agent lanes and name where they disagree.

Both lanes RUN a model, so the command is metered: it defaults to the CI container and ``--local`` is the host escape.
"""

import typer

from teatree.cli.eval.docker import DockerUnavailableError, run_eval_in_docker
from teatree.cli.eval.metered_routing import should_route_to_docker, warn_local_metered
from teatree.cli.eval.multi_trial import MatrixColumn, TrialPolicy, collect_matrix_rows
from teatree.eval.backends import API_BACKEND, PYDANTIC_AI_BACKEND, make_runner
from teatree.eval.discovery import discover_specs
from teatree.eval.matrix import MatrixRow
from teatree.eval.model_resolution import resolve_eval_model, resolve_spec_tier
from teatree.utils.django_bootstrap import ensure_django

PARITY_LANES = (API_BACKEND, PYDANTIC_AI_BACKEND)
#: Two lanes agree on a scenario only when both MEASURED it the same way.
_MEASURED_VERDICTS = frozenset({"pass", "fail"})


def parity(
    names: list[str] | None = typer.Argument(None, help="Scenario names; every scenario when omitted."),
    local: bool = typer.Option(  # noqa: FBT001 — typer boolean flag, not a positional bool foot-gun.
        False,
        "--local",
        help="Run on the HOST instead of the default CI container — a quick local check only.",
    ),
) -> None:
    """Grade the scenarios on the api and pydantic_ai lanes; exit 1 unless both lanes measure each one alike."""
    if should_route_to_docker(metered=True, local=local):
        try:
            raise typer.Exit(code=run_eval_in_docker(["parity", *(names or [])]))
        except DockerUnavailableError as exc:
            typer.echo(str(exc), err=True)
            raise typer.Exit(code=2) from None
    if local:
        warn_local_metered(metered=True)
    ensure_django()
    specs = sorted((spec for spec in discover_specs() if not names or spec.name in names), key=lambda spec: spec.name)
    if unknown := sorted(set(names or ()) - {spec.name for spec in specs}):
        typer.echo(f"unknown scenario(s): {', '.join(unknown)}", err=True)
        raise typer.Exit(code=2)
    runners = {lane: make_runner(lane) for lane in PARITY_LANES}
    verdicts: dict[str, dict[str, str]] = {spec.name: {} for spec in specs}
    for lane, runner in runners.items():
        column = MatrixColumn(tag=lane, model_for=resolve_eval_model, tier_for=resolve_spec_tier)
        for row in collect_matrix_rows(specs, [column], runner=runner, policy=TrialPolicy(trials=1, require="all")):
            verdicts[row.scenario][lane] = _verdict(row)
    agreed = 0
    for name, by_lane in verdicts.items():
        if len(shared := set(by_lane.values())) == 1 and shared <= _MEASURED_VERDICTS:
            agreed += 1
            typer.echo(f"{name}: {by_lane[API_BACKEND]} on both lanes")
        else:
            typer.echo(f"{name}: " + ", ".join(f"{lane} {verdict}" for lane, verdict in by_lane.items()))
    typer.echo(f"the lanes agree on {agreed} of {len(specs)} scenarios")
    if agreed != len(specs):
        raise typer.Exit(code=1)


def _verdict(row: MatrixRow) -> str:
    if row.errored:
        return "error"
    if row.harness_failed:
        return "harness failed"
    if row.skipped:
        return "skip"
    return "pass" if row.passed else "fail"

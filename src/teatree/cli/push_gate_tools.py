"""``t3 tool push-gate`` — plan (or run) the safety-biased scoped push gate.

Registers onto the shared ``tool_app`` (side-effect import from ``cli/__init__``,
mirroring ``comment_density_tools`` / ``test_path_mirror_tools``). The planning +
execution live in :mod:`teatree.quality.push_gate`; this module is the thin CLI
surface. It plans the diff and either prints the plan (``--json`` / ``--emit-cmd`` / default
human report) or executes the two scoped sweeps (``--run``).
"""

import json
from pathlib import Path
from typing import TYPE_CHECKING, NoReturn

import typer

from teatree.core.quality_job_route import QualityJobRoute
from teatree.quality.brief_constraints import ConstraintViolation
from teatree.quality.changed_set import ChangedSetError
from teatree.quality.push_gate import PushGatePlan, resolve_plan, run_push_gate, sweep_command
from teatree.utils.django_bootstrap import ensure_django
from teatree.utils.git_containment.checkout_content import QualityTool
from teatree.utils.run import CommandFailedError

if TYPE_CHECKING:
    from teatree.core.models import Ticket


def _ticket_for_worktree(repo_root: Path) -> "Ticket | None":
    ensure_django()
    from teatree.core.models import Worktree

    worktree = Worktree.objects.filter(extra__worktree_path=str(repo_root.resolve())).select_related("ticket").first()
    return worktree.ticket if worktree is not None else None


def _emit_cmd(plan: PushGatePlan, repo_root: Path) -> str:
    scope = "WHOLE-TREE" if plan.astgrep_scope is None else (" ".join(str(p) for p in plan.astgrep_scope) or "(none)")
    # A target-less plan runs no sweep at all. Emitting the bare command would hand
    # the reader something that DOES run — pytest would fall back to its own testpaths.
    invocation = (
        " ".join(sweep_command(repo_root, plan.doctest_targets))
        if plan.doctest_targets
        else "doctest sweep: (none — no changed module to sweep)"
    )
    return f"{invocation}\nast-grep scope: {scope}"


def _plan_as_dict(plan: PushGatePlan) -> dict:
    return {
        "is_full": plan.is_full,
        "reason": plan.reason,
        "doctest_targets": [str(t) for t in plan.doctest_targets],
        "astgrep_scope": None if plan.astgrep_scope is None else [str(p) for p in plan.astgrep_scope],
    }


def _constraint_violations(repo_root: Path, base: str) -> tuple[ConstraintViolation, ...]:
    from teatree.db.postgres.base import ControlDatabaseUnsetError

    try:
        ticket = _ticket_for_worktree(repo_root)
    except ControlDatabaseUnsetError:
        typer.echo(
            "brief constraints: not checked here, where no control database is named; the merge gate checks them",
            err=True,
        )
        return ()
    if ticket is None:
        return ()
    from teatree.core.gates.merge_quality_gate import ticket_brief_constraint_violations

    return ticket_brief_constraint_violations(ticket, worktree=repo_root, base_ref=base, include_claimed=True)


def _run_gate(plan: PushGatePlan, cwd: Path, base: str) -> NoReturn:
    """The brief constraints here, then the two sweeps here or, in a control-plane role, in one."""
    try:
        violations = _constraint_violations(cwd, base)
    except (ChangedSetError, CommandFailedError, OSError) as exc:
        typer.echo(f"brief constraints could not be verified: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    if violations:
        for violation in violations:
            typer.echo(f"brief constraint FAILED ({violation.kind}): {violation.detail}", err=True)
        raise typer.Exit(code=1)
    if (routed := QualityJobRoute.run(QualityTool.PUSH_GATE, cwd, base=base)) is not None:
        routed.exit()
    result = run_push_gate(plan, repo_root=cwd)
    for note in (*result.stage_lines(plan), *result.notes):
        typer.echo(note)
    if result.astgrep_findings:
        typer.echo(f"ast-grep findings ({len(result.astgrep_findings)}):")
        for finding in result.astgrep_findings:
            typer.echo(f"  {finding['check_id']}  {finding['path']}:{finding['start']['line']}")
    raise typer.Exit(code=result.exit_code)


def push_gate_command(
    base: str = typer.Option("origin/main", "--base", help="Merge-base ref for the changed set."),
    *,
    output_json: bool = typer.Option(False, "--json", help="Emit the machine-readable plan."),
    emit_cmd: bool = typer.Option(False, "--emit-cmd", help="Print the scoped doctest command + ast-grep scope."),
    run: bool = typer.Option(False, "--run", help="Execute the two scoped sweeps and exit non-zero on failure."),
) -> None:
    """Plan (or ``--run``) the incremental push gate: scoped doctest + ast-grep, FULL-fallback.

    A provably local diff is scoped; every uncertainty runs the whole sweep.
    The CI whole-tree backstop remains in place.
    """
    cwd = Path.cwd()
    plan = resolve_plan(base, cwd=cwd)

    if output_json:
        typer.echo(json.dumps(_plan_as_dict(plan), indent=2))
        return
    if emit_cmd:
        typer.echo(_emit_cmd(plan, cwd))
        return
    if run:
        _run_gate(plan, cwd, base)

    typer.echo(plan.report())
    typer.echo(f"reason: {plan.reason}")


def register(app: typer.Typer) -> None:
    """Register this module's ``t3 tool`` command(s) onto *app* (called from ``cli/__init__``)."""
    app.command("push-gate")(push_gate_command)

"""``t3 worker`` — the singleton loop-timer worker + its lifecycle controls.

The worker acquires the ``worker`` flock singleton and runs K pinned ``django_tasks_db``
executor threads that drain the self-rescheduling loop-timer chains (no OS cron /
systemd). The worker owns the tick cadence and runs only in a Kubernetes pod
(:func:`teatree.core.runtime_host.require_kubernetes`). Bare ``t3 worker`` runs the worker (the ``run`` alias — one
documented invocation path); ``status``, ``drain`` and ``stop`` are the operator controls.

``drain`` closes admission without stopping anything (the deploy verb — a fresh container
boot clears the gate). ``stop`` drains, signals the flock holder, and PROVES the outcome
against the kernel flock probe, leaving ``worker_quiescing`` in a state the operator is told
about rather than one they must discover.
"""

import json
import os
from typing import TYPE_CHECKING, TypedDict

import typer

from teatree.cli.worker_status import (
    admission_line,
    agent_admission_report,
    deploy_drain_report,
    factory_figures_report,
    holder_lines,
    pending_rows_report,
)
from teatree.config.control_database import control_db_url
from teatree.core.runtime_host import require_kubernetes
from teatree.git_sha import is_full_git_sha
from teatree.loop.drain import DEFAULT_DRAIN_TIMEOUT_SECONDS

if TYPE_CHECKING:
    from teatree.loop.drain import DrainProgress, DrainReport
    from teatree.loop.worker_lifecycle import StopReport


class DrainPayload(TypedDict):
    """The JSON shape ``stop --json`` emits for a completed drain."""

    outcome: str
    still_claimed: list[int]


worker_app = typer.Typer(
    name="worker",
    help=(
        "The singleton loop-timer worker. Bare `t3 worker` runs it (the cadence "
        "owner). `status` reports the live holder + how many loops the active preset admits "
        "+ whether loops actually tick (it EXITS NON-ZERO on a stale fleet) + how the agent "
        "admission ceiling is derived; `drain` quiesces admission without stopping "
        "anything; `stop` ends the live worker and verifies it against the flock."
    ),
    no_args_is_help=False,
    invoke_without_command=True,
)

#: Printed whenever the admission gate is left ON — the recovery must be discoverable from
#: the command that closed it, never only from the source.
_QUIESCED_NOTICE = (
    "NOTE worker_quiescing is ON — the claim path admits ZERO new work until a deploy's fresh init "
    "clears it. Clear it now with `t3 <overlay> config_setting set worker_quiescing false`. "
    "To freeze the factory, use `t3 loop preset use off --reason maintenance` instead."
)


def _run_worker() -> None:
    """Run the singleton loop-timer worker in the foreground (the cadence owner)."""
    from teatree.utils.singleton import PytestHomeGuard

    require_kubernetes()
    PytestHomeGuard.refuse_external_database(control_db_url(os.environ))
    from teatree.utils.django_bootstrap import ensure_django

    ensure_django()

    from django.core.management import call_command

    call_command("worker")


@worker_app.callback(invoke_without_command=True)
def _worker_root(ctx: typer.Context) -> None:
    """Bare ``t3 worker`` runs the worker; a subcommand (`status`/`drain`/`stop`) takes over."""
    if ctx.invoked_subcommand is None:
        _run_worker()


@worker_app.command("run")
def run_command() -> None:
    """Run the singleton loop-timer worker — the cadence owner."""
    _run_worker()


@worker_app.command("reclaim")
def reclaim_command(
    budget_seconds: int = typer.Option(90, "--budget-seconds", min=1, max=240),
) -> None:
    """Run a bounded disk reclaim in the worker venue before a deploy build."""
    from teatree.cli.worker_reclaim import run_reclaim

    for line in run_reclaim(budget_seconds=budget_seconds):
        typer.echo(line)


def _flock_holder_pid() -> int | None:
    from teatree.utils.singleton import WORKER_SINGLETON, default_pid_path, read_pid

    return read_pid(default_pid_path(WORKER_SINGLETON))


def _timer_counts() -> dict[str, dict[str, int]]:
    """Per-loop ``{ready, running}`` ``loop_timer`` counts across the set that SHOULD be chained.

    Keyed on the chain membership (the effective verdict), so a preset-admitted loop with
    zero timers shows up as the ``0/0`` it is. Keyed on ``Loop.enabled`` the diagnostic
    silently omitted exactly the starved loops it existed to surface.
    """
    from teatree.loops.chain_membership import timer_chain_loop_names
    from teatree.loops.timer_chains import pending_loop_timers, running_loop_timers

    return {
        name: {"ready": len(pending_loop_timers(name)), "running": len(running_loop_timers(name))}
        for name in sorted(timer_chain_loop_names())
    }


def _timer_total(timers: dict[str, dict[str, int]], kind: str) -> int:
    return sum(counts[kind] for counts in timers.values())


@worker_app.command("status")
def status_command(*, json_output: bool = typer.Option(False, "--json", help="Emit the status as JSON.")) -> None:
    """Report the worker: flock holder, admitted loops, timers, staleness, admission ceiling and pending rows.

    Exits NON-ZERO when the loop fleet is stale.
    """
    # The flock and the READY timer rows both sit BEFORE the admission verdict that
    # decides a tick, so both read green while nothing happens.
    # ``loop_health`` is the reading that closes that gap, and it is a GATE — a health
    # surface that cannot fail is the one that let a seven-hour freeze look healthy.
    from teatree.utils.django_bootstrap import ensure_django

    ensure_django()

    from django.utils import timezone

    from teatree.core.admission.measured_runtime import report_only
    from teatree.loops.loop_staleness import loop_health
    from teatree.utils.singleton import WORKER_SINGLETON, default_pid_path, flock_is_held, read_holder

    holder = _flock_holder_pid()
    # The pid file can be missing/stale while a worker actually holds the kernel flock
    # (the pid file is diagnostic; the flock is the lock). Fall back to the flock probe
    # so status never prints a false "NOT running" while loops are advancing.
    flock_held = flock_is_held(WORKER_SINGLETON, pid_path=default_pid_path(WORKER_SINGLETON))
    timers = _timer_counts()
    running = holder is not None or flock_held
    # Only a LIVE holder has a context worth reporting; the record left by a dead worker
    # is reused in place on the next acquire and describes nobody.
    record = read_holder(default_pid_path(WORKER_SINGLETON)) if running else None
    health = loop_health(timezone.now())
    with report_only():
        agent_line, agent_json = agent_admission_report()
        pending_lines, pending_json = pending_rows_report()
    drain_line, drain_json = deploy_drain_report()
    figures_line, figures_json = factory_figures_report()

    if json_output:
        typer.echo(
            json.dumps(
                {
                    "running": running,
                    "holder_pid": holder,
                    "holder": record.context.as_json() if record is not None else None,
                    "flock_held": flock_held,
                    "timers": timers,
                    "quiescing": drain_json,
                    # The admission verdict comes from ``health``: the fail-safe reader the
                    # chain itself gates on, so the JSON cannot report a posture the timers
                    # do not obey.
                    **health.as_json(),
                    "agent_admission": agent_json,
                    "pending": pending_json,
                    "figures": figures_json,
                }
            )
        )
        raise typer.Exit(0 if health.ok else 1)

    if holder is not None:
        state = f"RUNNING (pid {holder})"
    elif flock_held:
        state = "RUNNING (flock held; pid file missing/stale)"
    else:
        state = "NOT running"
    typer.echo(f"worker: {state}")
    for line in holder_lines(record):
        typer.echo(line)
    typer.echo(admission_line(health))
    typer.echo(agent_line)
    typer.echo(figures_line)
    for line in pending_lines:
        typer.echo(line)
    if drain_line:
        typer.echo(drain_line)
    if health.fleet_admits and not running:
        typer.echo("The active preset admits work but no worker is running — the worker pod is down.")
    typer.echo(
        f"loop timers: {len(timers)} enabled loop(s), "
        f"{_timer_total(timers, 'ready')} READY, {_timer_total(timers, 'running')} RUNNING"
    )
    for line in health.lines():
        typer.echo(line)
    if not health.ok:
        raise typer.Exit(1)


#: Exit code for a drain refused before it touched anything (a malformed or non-live generation).
_REFUSED_EXIT = 2

#: Exit code for a drain that hit its grace window with work still in flight —
#: distinct from 0 (drained), so deploy.sh can tell the two apart and proceed
#: knowing a stuck task re-queues via its lease lapse.
_GRACE_EXCEEDED_EXIT = 3

#: Exit code for a drain the database stopped (a locked or unreadable control DB): nothing in flight was judged.
_COULD_NOT_RUN_EXIT = 5

#: The idle timeout of an SSH link: a silent wait longer than this ends the deploy before the swap that clears
#: `worker_quiescing`.
OBSERVED_SSH_IDLE_TIMEOUT_SECONDS = 276.0
#: Heartbeat cadence, chosen to leave room for several missed lines inside that window.
_PROGRESS_ECHO_INTERVAL_SECONDS = 60.0


class _DrainHeartbeat:
    """Echo at most one drain progress line per :data:`_PROGRESS_ECHO_INTERVAL_SECONDS`.

    Writes to STDERR so `--json` stdout stays a single parseable document, and relies
    on ``click.echo``'s unconditional flush: the deploy reaches this through
    `docker compose exec -T`, whose piped stdio Python would otherwise block-buffer —
    an unflushed heartbeat never reaches the transport it exists to keep alive.
    """

    def __init__(self) -> None:
        self._next_at = 0.0

    def __call__(self, progress: "DrainProgress") -> None:
        if progress.waited_seconds < self._next_at:
            return
        self._next_at = progress.waited_seconds + _PROGRESS_ECHO_INTERVAL_SECONDS
        typer.echo(
            f"draining: {len(progress.still_claimed)} task(s) still in flight after {progress.waited_seconds:.0f}s",
            err=True,
        )


@worker_app.command("drain")
def drain_command(
    *,
    timeout: int = typer.Option(
        DEFAULT_DRAIN_TIMEOUT_SECONDS, "--timeout", help="Grace seconds to wait for in-flight tasks to checkpoint."
    ),
    poll_interval: float = typer.Option(5.0, "--poll-interval", help="Seconds between in-flight checks."),
    generation: str = typer.Option(
        "", "--generation", help="Drain only this image generation (a 40-hex sha); omit to quiesce the whole worker."
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit the outcome as JSON."),
) -> None:
    """Quiesce the worker and wait for in-flight tasks to checkpoint (drain-then-deploy).

    Sets ``worker_quiescing`` ON so the claim/admission path admits ZERO new work, and
    every in-flight run interrupts itself at its next heartbeat and parks PENDING with its
    session id, to resume on the fresh worker. Waits up to ``--timeout`` seconds for every
    live CLAIMED lease to clear — the supervisor is never stopped and no in-flight
    sub-agent is killed. Exits 0 when the worker is drained; exits ``_GRACE_EXCEEDED_EXIT``
    (naming the still-CLAIMED task pks) when the grace lapses, so a deploy can proceed
    knowing a run that could not checkpoint re-queues via its lease lapse. A database error
    (a locked control DB) prints ``could-not-run: <error>`` and exits ``_COULD_NOT_RUN_EXIT``. The wait
    heartbeats to stderr while it runs, so the deploy's SSH session never idles out
    mid-drain and takes the deploy with it.

    THE WORKER IS LEFT QUIESCED: this command stops nothing. A fresh container boot
    (the container entrypoint) clears the gate; so does the doctor's stranded-quiescing
    self-heal (:mod:`~teatree.cli.doctor.self_heal_quiescing`), but only once the
    gate has stood for longer than a real deploy could still explain (currently ~20
    minutes with liveness proving the convergence dead, ~60 minutes on age alone) — a
    drain held deliberately past that window is auto-cleared, not respected. Before
    then, or with the doctor not run, nothing clears it, so the box keeps
    running while admitting no work until you run
    `t3 <overlay> config_setting set worker_quiescing false`.
    To end the worker rather than merely quiesce it, use `t3 worker stop`.

    `--generation <sha>` drains ONE image generation instead and leaves `worker_quiescing` alone:
    that generation's registry row goes DRAINING with `--timeout` as its deadline, only the claims
    it stamped are waited on, and the worker is NOT left quiesced — once the deadline passes with no
    successor serving or inside its starting lease, that generation's own claim path re-opens it.
    """
    from teatree.utils.django_bootstrap import ensure_django

    ensure_django()

    from django.db import OperationalError

    from teatree.config.resolution import worker_is_quiescing
    from teatree.loop.drain import DrainOutcome, DrainPacing, GenerationNotDrainableError, drain_worker

    if generation and not is_full_git_sha(generation):
        typer.echo(f"refused: --generation takes a full 40-hex commit sha, got {generation!r}", err=True)
        raise SystemExit(_REFUSED_EXIT)
    try:
        report = drain_worker(
            timeout=timeout,
            generation=generation,
            pacing=DrainPacing(poll_interval=poll_interval),
            on_progress=_DrainHeartbeat(),
        )
    except GenerationNotDrainableError as exc:
        typer.echo(f"refused: {exc}", err=True)
        raise SystemExit(_REFUSED_EXIT) from exc
    except OperationalError as exc:
        typer.echo(f"could-not-run: {' '.join(str(exc).split())}")
        raise SystemExit(_COULD_NOT_RUN_EXIT) from exc
    quiescing = worker_is_quiescing()
    if json_output:
        typer.echo(
            json.dumps(
                {
                    "outcome": report.outcome.value,
                    "waited_seconds": round(report.waited_seconds, 3),
                    "still_claimed": report.still_claimed,
                    "worker_quiescing": quiescing,
                    "generation": generation,
                }
            )
        )
    else:
        if report.outcome is DrainOutcome.DRAINED:
            typer.echo(f"drained: no in-flight tasks after {report.waited_seconds:.0f}s — safe to deploy")
        else:
            pks = ", ".join(str(pk) for pk in report.still_claimed) or "(none listed)"
            typer.echo(
                f"grace-exceeded: {len(report.still_claimed)} task(s) still CLAIMED after "
                f"{report.waited_seconds:.0f}s: {pks}"
            )
            for pk in report.still_claimed:
                typer.echo(
                    f"task {pk} refused park: no safe checkpoint was recorded before {timeout}s; task remains CLAIMED"
                )
        if quiescing:
            typer.echo(_QUIESCED_NOTICE)
    if report.outcome is DrainOutcome.GRACE_EXCEEDED:
        raise SystemExit(_GRACE_EXCEEDED_EXIT)


#: Exit code for a stop that did not reach the state it was asked for — a worker still holding
#: the flock. Distinct from drain's 3 (quiesced but work still in flight).
_STOP_FAILED_EXIT = 4


@worker_app.command("stop")
def stop_command(
    *,
    drain: bool = typer.Option(
        True, "--drain/--no-drain", help="Quiesce and wait for in-flight tasks before signalling (default)."
    ),
    timeout: int = typer.Option(
        DEFAULT_DRAIN_TIMEOUT_SECONDS, "--timeout", help="Grace seconds for the drain (ignored with --no-drain)."
    ),
    exit_timeout: float = typer.Option(60.0, "--exit-timeout", help="Seconds to wait for the flock to be released."),
    json_output: bool = typer.Option(False, "--json", help="Emit the outcome as JSON."),
) -> None:
    """Stop the running singleton worker gracefully and VERIFY that it exited.

    Drains first (the same ``drain_worker`` `t3 worker drain` runs) so no in-flight
    sub-agent is killed, then SIGINTs the flock holder — located by the kernel flock
    probe plus the pid the holder recorded under the lock, never by a scan for a
    plausible pid — and waits up to ``--exit-timeout`` for the flock to be RELEASED.
    A worker that does not exit is reported as such, with its pid, and exits non-zero.

    ``worker_quiescing`` is always put back exactly as the stop found it, so a failed
    stop can never leave the box admitting nothing; whenever the gate is still ON at
    the end (you had quiesced it yourself before), the output says so and names the
    command that clears it.
    """
    from teatree.utils.django_bootstrap import ensure_django

    ensure_django()

    from teatree.loop.worker_lifecycle import StopRequest, WorkerStopper

    report = WorkerStopper(
        StopRequest(drain=drain, drain_timeout=timeout, exit_timeout=exit_timeout),
        on_drain_progress=_DrainHeartbeat(),
    ).stop()
    _emit_stop(report, json_output=json_output)
    if not report.worker_gone:
        raise SystemExit(_STOP_FAILED_EXIT)


def _stop_headline(report: "StopReport") -> str:
    from teatree.loop.worker_lifecycle import StopOutcome

    if report.outcome is StopOutcome.NOT_RUNNING:
        return "not-running: no worker holds the flock — nothing to stop"
    if report.outcome is StopOutcome.STOPPED:
        return f"stopped: worker pid {report.holder_pid} exited after {report.waited_seconds:.0f}s (flock released)"
    if report.outcome is StopOutcome.NO_HOLDER_PID:
        return (
            "still-running: a worker holds the flock but no pid is recorded for it — refusing to guess "
            "which process to signal. Identify it with `ps ax | grep 't3 worker'` and SIGTERM it by hand."
        )
    return (
        f"still-running: pid {report.holder_pid} did not release the flock within "
        f"{report.waited_seconds:.0f}s — it is still alive. Check `t3 worker status`."
    )


def _drain_payload(report: "DrainReport | None") -> DrainPayload | None:
    if report is None:
        return None
    return {"outcome": report.outcome.value, "still_claimed": report.still_claimed}


def _emit_stop(report: "StopReport", *, json_output: bool) -> None:
    from teatree.loop.drain import DrainOutcome

    if json_output:
        typer.echo(
            json.dumps(
                {
                    "outcome": report.outcome.value,
                    "holder_pid": report.holder_pid,
                    "waited_seconds": round(report.waited_seconds, 3),
                    "worker_quiescing": report.quiescing,
                    "drain": _drain_payload(report.drain),
                }
            )
        )
        return

    typer.echo(_stop_headline(report))
    if report.drain is not None and report.drain.outcome is DrainOutcome.GRACE_EXCEEDED:
        pks = ", ".join(str(pk) for pk in report.drain.still_claimed) or "(none listed)"
        typer.echo(
            f"WARNING the drain grace lapsed with {len(report.drain.still_claimed)} task(s) still CLAIMED "
            f"({pks}) — they were signalled mid-flight and re-queue via their lease lapse."
        )
    if report.quiescing:
        typer.echo(_QUIESCED_NOTICE)


__all__ = ["worker_app"]

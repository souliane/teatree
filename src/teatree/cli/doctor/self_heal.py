"""Self-heal doctor checks — the detectors of a stopped factory.

A worker that is its own monitor takes the alerting down with it. These crash-proof
``_check_*`` detectors
surface the silent-failure classes as loud findings so the watchdog can DM the owner.
Each says REPAIRS or REPORTS:

- a free worker flock while the loop machinery has queued, overdue work (REPORTS),
- an ``execute_task`` claimed RUNNING with no live worker to finish it (REPORTS),
- enabled active work with no running or recently completed task attempt (REPORTS),
- a READY loop timer stale past 2x its cadence (a wedged drain) (REPORTS),
- a still-live ticket whose NEWEST task FAILED with no successor — the freeze signature (REPORTS),
- a preset admitting ZERO loops with every measured loop behind its cadence — a stopped
    fleet whose timers still go RUNNING -> SUCCESSFUL, so the heartbeat reads healthy (REPORTS),
- a ``worker_quiescing`` gate outliving any deploy that could explain it (REPAIRS when provably dead, else REPORTS),
- a Socket Mode listener whose heartbeat has gone silent (``self_heal_slack_listener`` — REPORTS),
- a Slack app-config token pair aging toward its 12-hour expiry, past which it is
    unrecoverable (``self_heal_slack_config_token`` — REPAIRS, it auto-rotates),
- a ``loop:<name>``/``t3-master`` lease held by a dead session past TTL (REPAIRS).

Each returns ``bool`` — ``False`` is a hard FAIL that reddens ``t3 doctor`` (and so
the watchdog's ``t3 doctor --json``). A detector that cannot read its evidence is a FAIL
naming the error (``crashed_check``) and never aborts the run: the other detectors still answer.
"""

import datetime as dt
import json
from collections.abc import Callable

import typer

from teatree.cli.doctor.crashed_check import crashed_check
from teatree.cli.doctor.self_heal_frozen_fleet import check_frozen_fleet_under_kill_switch
from teatree.cli.doctor.self_heal_quiescing import check_stranded_quiescing_gate
from teatree.cli.doctor.self_heal_slack_config_token import check_slack_config_token_fresh
from teatree.cli.doctor.self_heal_slack_listener import check_slack_listener_alive
from teatree.cli.doctor.self_heal_task_activity import check_task_attempt_activity

#: A READY loop timer older than this multiple of its cadence is a stalled drain.
_STALE_TIMER_CADENCE_MULTIPLIER = 2
#: Floor so a fast (e.g. 60s) loop's timer does not flap on ordinary tick jitter.
_MIN_STALE_TIMER_SECONDS = 300
#: A loop with no interval/daily cadence falls back to this nominal cadence.
_DEFAULT_CADENCE_SECONDS = 300


class _Probe:
    """Crash-tolerant reads of the loop/worker/clone state the checks aggregate.

    Grouped as static methods so the module stays under the module-health
    public-function cap while each detector stays a thin, single-concern
    ``_check_*`` wrapper.
    """

    @staticmethod
    def fleet_admits_work() -> bool:
        from teatree.loops.enable_verdict import fleet_admits_work

        return fleet_admits_work()

    @staticmethod
    def worker_flock_free() -> bool:
        from teatree.utils.singleton import WORKER_SINGLETON, flock_is_held

        return not flock_is_held(WORKER_SINGLETON)

    @staticmethod
    def _cadence_seconds(loop_row: object) -> int:
        delay = getattr(loop_row, "delay_seconds", None)
        if isinstance(delay, int) and delay > 0:
            return delay
        return _DEFAULT_CADENCE_SECONDS

    @staticmethod
    def overdue_ready_timers(now: dt.datetime) -> list[tuple[str, dt.datetime, int]]:
        """``(loop_name, run_after, threshold_seconds)`` for READY timers overdue past 2x cadence."""
        from django.tasks import TaskResultStatus
        from django_tasks_db.models import DBTaskResult

        from teatree.core.models import Loop
        from teatree.loops.timer_chains import _loop_timer_path

        loops = {row.name: row for row in Loop.objects.all()}
        overdue: list[tuple[str, dt.datetime, int]] = []
        rows = DBTaskResult.objects.filter(task_path=_loop_timer_path(), status=TaskResultStatus.READY)
        for row in rows:
            args = row.args_kwargs.get("args") or []
            if not args:
                continue
            name = args[0]
            cadence = _Probe._cadence_seconds(loops.get(name))
            threshold = max(_STALE_TIMER_CADENCE_MULTIPLIER * cadence, _MIN_STALE_TIMER_SECONDS)
            if row.run_after is not None and row.run_after < now - dt.timedelta(seconds=threshold):
                overdue.append((name, row.run_after, threshold))
        return overdue

    @staticmethod
    def stranded_runner_results(now: dt.datetime) -> list[tuple[str, dt.datetime]]:
        """``(job_id, started_at)`` for ``execute_task`` RUNNING past the stranded grace."""
        from django.tasks import TaskResultStatus
        from django_tasks_db.models import DBTaskResult

        from teatree.core.tasks import STRANDED_JOB_GRACE_SECONDS, execute_task

        cutoff = now - dt.timedelta(seconds=STRANDED_JOB_GRACE_SECONDS)
        rows = DBTaskResult.objects.filter(
            task_path=execute_task.module_path,
            status=TaskResultStatus.RUNNING,
        )
        return [(str(row.id), row.started_at) for row in rows if row.started_at is not None and row.started_at < cutoff]

    @staticmethod
    def parse_findings(text: str) -> list[dict[str, str]]:
        """Split doctor echo lines into ``{"level", "message", "identity"}`` records for ``--json``.

        The doctor convention prefixes every line with its level token
        (``FAIL`` / ``WARN`` / ``OK``); a line without a recognised token is
        carried as an ``INFO`` record so nothing is dropped.

        ``identity`` is the volatility-normalized form the watchdog keys its owner DM on
        (:func:`~teatree.cli.doctor.finding_digest.finding_identity`), so an unchanged
        condition whose message carries a ticking counter re-pages nobody.
        """
        from teatree.cli.doctor.finding_digest import finding_identity

        findings: list[dict[str, str]] = []
        for raw in text.splitlines():
            line = raw.rstrip()
            if not line.strip():
                continue
            token = line.split(maxsplit=1)[0]
            level = token if token in {"FAIL", "WARN", "OK"} else "INFO"
            message = line[len(token) :].strip() if level != "INFO" else line.strip()
            findings.append({"level": level, "message": message, "identity": finding_identity(message)})
        return findings


def _check_loop_worker_alive() -> bool:
    """FAIL when the worker flock is free while overdue loop work is queued.

    The keystone silent-freeze signature: the active preset admits work, no
    process holds the worker flock, AND at least one READY loop timer is overdue
    past 2x its cadence — so queued loop work exists that nothing is draining.
    Gating on the overdue-timer evidence (not the bare free flock, which the
    softer ``_check_worker_running`` WARN already surfaces) keeps a dev box that
    simply has no worker running from reddening, while the box's genuinely dead
    worker is caught loudly.
    """
    try:
        if not (_Probe.fleet_admits_work() and _Probe.worker_flock_free()):
            return True
        overdue = _Probe.overdue_ready_timers(_now())
    except Exception as exc:  # noqa: BLE001 — a self-heal probe must never crash the doctor run
        return crashed_check("Loop-worker-alive", exc)
    if not overdue:
        return True
    names = ", ".join(sorted({name for name, _, _ in overdue}))
    typer.echo(
        f"FAIL  No worker holds the loop flock but {len(overdue)} loop timer(s) are overdue "
        f"({names}) — the loops are silently dead. The worker pod is down."
    )
    return False


def _check_stranded_task() -> bool:
    """FAIL when an ``execute_task`` is RUNNING past its grace with no live worker.

    A headless task claimed RUNNING whose executor died leaves the row RUNNING
    forever — nothing will ever finish it, and the ticket silently freezes. When
    the worker flock is also free there is provably no live worker to complete
    it; the started-at grace absorbs a brief worker restart.
    """
    try:
        if not _Probe.worker_flock_free():
            return True
        stranded = _Probe.stranded_runner_results(_now())
    except Exception as exc:  # noqa: BLE001 — a self-heal probe must never crash the doctor run
        return crashed_check("Stranded-headless-task", exc)
    if not stranded:
        return True
    ids = ", ".join(job_id for job_id, _ in stranded)
    typer.echo(
        f"FAIL  {len(stranded)} execute_task job(s) are RUNNING with no live worker to "
        f"finish them ({ids}) — the claiming executor died mid-run and the ticket is frozen. "
        f"The worker pod is down or restarting; the reconciler re-heads the chain."
    )
    return False


def _check_task_attempt_activity() -> bool:
    return check_task_attempt_activity(now=_now(), runner_on=_Probe.fleet_admits_work)


def _check_stale_loop_timer() -> bool:
    """FAIL when a READY loop timer is older than 2x its cadence (a wedged drain).

    Worker-agnostic: catches a worker that holds the flock but is wedged (its
    timers pile up unconsumed) as well as one that is down. A READY loop timer
    whose ``run_after`` predates ``now - 2 x cadence`` should already have fired.
    """
    try:
        overdue = _Probe.overdue_ready_timers(_now())
    except Exception as exc:  # noqa: BLE001 — a self-heal probe must never crash the doctor run
        return crashed_check("Stale-loop-timer", exc)
    if not overdue:
        return True
    # Collapse to ONE FAIL summary keyed on the SET of overdue timers (sorted
    # names, no timestamps): the watchdog digests FAIL findings into its DM key, so
    # a volatile ``run_after`` in the summary would re-DM the whole bundle every pass
    # even when the set is unchanged (#owner-messaging). The per-timer ``run_after``
    # detail goes on non-FAIL lines — visible in ``t3 doctor``, excluded from the
    # dedup body.
    names = sorted(name for name, _run_after, _threshold in overdue)
    typer.echo(
        f"FAIL  {len(names)} loop timer(s) READY but overdue past 2x cadence: "
        f"{', '.join(names)}. The drain is stalled; check the worker "
        f"(`t3 worker status` / worker logs)."
    )
    for name, run_after, threshold in sorted(overdue):
        typer.echo(
            f"INFO    {name}: due {run_after.isoformat()}, past 2x its "
            f"{threshold // _STALE_TIMER_CADENCE_MULTIPLIER}s cadence."
        )
    return False


def _check_failed_tasks_on_live_tickets() -> bool:
    """FAIL on silent freezes and WARN on explicitly parked newest task failures.

    The decision rule: a non-terminal ticket whose newest task
    FAILED and which nothing re-dispatched is either re-dispatched or explicitly parked,
    never left in neither state. A ticket that DOES carry a successor is being advanced,
    so naming it says nothing an operator can act on — and a line of dozens of
    unactionable names is how a real freeze becomes invisible among them.

    Newest is by ``pk``: an ``AutoField`` is monotonic and never null, where
    ``Task.created_at`` is nullable and would order legacy rows arbitrarily.

    Synthetic rows are excluded. A
    ``<scheme>://<overlay>`` loop-cadence anchor is a recurring schedule with no
    terminal state to reach, and a bare-number ``issue_url`` is malformed debris
    whose real, terminal ticket exists separately. Neither is frozen deliverable
    work, yet both render as forge-looking numbers and pin a permanent,
    unactionable FAIL. A ticket with no forge issue at all (``""`` /
    ``auto:<branch>``) is ordinary work and still counts.
    """
    try:
        from teatree.core.factory.parked_tickets import parked_failed_tasks, silent_freeze_tasks

        numbers = sorted({task.ticket.ticket_number for task in silent_freeze_tasks()})
        parked_count = len(parked_failed_tasks())
    except Exception as exc:  # noqa: BLE001 — a self-heal probe must never crash the doctor run
        return crashed_check("Failed-task-on-live-ticket", exc)
    if parked_count:
        typer.echo(f"WARN  {parked_count} ticket(s) are explicitly parked after a failed task.")
    if not numbers:
        return True
    listed = ", ".join(f"#{number}" for number in numbers)
    typer.echo(
        f"FAIL  The newest task FAILED with no successor on {len(numbers)} non-terminal ticket(s) "
        f"({listed}) — the silent-freeze signature: work died and nothing is advancing the ticket. "
        f"Re-dispatch each, or park it with a reason."
    )
    return False


def _check_dead_owner_lease() -> bool:
    """AUTO-REPAIR (not just FAIL) a loop lease held by a dead session past TTL.

    Reclaims every ``loop:<name>``/``t3-master`` lease whose owning session is provably
    dead (crashed, or a reused / cross-namespace pid) and reports the heal. Conservative,
    idempotent; an error is a FAIL and never aborts the run.
    """
    try:
        from teatree.core.models import LoopLease

        reclaimed = LoopLease.objects.reclaim_dead_owner_leases()
    except Exception as exc:  # noqa: BLE001 — a self-heal probe must never crash the doctor run
        return crashed_check("Dead-owner-lease", exc)
    if reclaimed:
        typer.echo(
            f"WARN  Auto-reclaimed {len(reclaimed)} loop lease(s) held by a dead session past TTL "
            f"({', '.join(sorted(reclaimed))}) — returned to the pool for a live worker to drive."
        )
    return True


def _now() -> dt.datetime:
    from django.utils import timezone

    return timezone.now()


def run_self_heal_checks() -> bool:
    """Run every self-heal detector; return ``False`` if any hard FAILs.

    The single entry point ``t3 doctor`` wires into its check sequence, so the
    silent-freeze classes flip the doctor exit code the watchdog container keys on.
    """
    checks: tuple[Callable[[], bool], ...] = (
        _check_loop_worker_alive,
        _check_stranded_task,
        _check_task_attempt_activity,
        _check_stale_loop_timer,
        _check_failed_tasks_on_live_tickets,
        check_frozen_fleet_under_kill_switch,
        check_stranded_quiescing_gate,
        check_slack_listener_alive,
        check_slack_config_token_fresh,
        _check_dead_owner_lease,
    )
    ok = True
    for check in checks:
        ok = check() and ok
    return ok


def check_as_json(run_checks: Callable[[], bool]) -> bool:
    """Run *run_checks* capturing its echoes and emit ``{"ok", "findings"}`` JSON.

    The ``t3 doctor --json`` surface the watchdog container consumes: it inspects
    ``ok`` for the exit verdict and ``findings`` (level-tagged) for the DM body.
    *run_checks* is a zero-arg callable that already carries the resolved
    ``repair`` value, so the JSON path never re-invokes with repair implicitly
    enabled.

    A RAISING check emits the JSON anyway, with the exception as a FAIL finding.
    The line is written only after ``run_checks()`` RETURNS, so a check that dies
    on an import would produce ZERO BYTES, and the watchdog would name no cause. The
    crash is turned into the one thing a silent outage never gives you: a red
    verdict that names itself. Findings echoed before the crash are kept, so the
    checks that DID run are not lost with the one that failed.
    """
    import contextlib
    import io

    buffer = io.StringIO()
    try:
        with contextlib.redirect_stdout(buffer):
            ok = run_checks()
    except Exception as exc:  # noqa: BLE001 — a crashed doctor must still emit a verdict naming its cause
        ok = False
        buffer.write(f"FAIL  doctor crashed: {type(exc).__name__}: {exc}\n")
    typer.echo(json.dumps({"ok": ok, "findings": _Probe.parse_findings(buffer.getvalue())}))
    return ok

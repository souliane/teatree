"""The driver for the loops every OTHER driver excludes.

``directive_loop`` and ``dream`` carry ``MiniLoop.off_live_tick``, which
excludes them from BOTH drivers the live plane offers:
:func:`teatree.loops.loop_table._loop_admitted` returns ``False`` before the fan-out
builds a job, and :func:`teatree.loops.chain_membership.timer_chain_loop_names`
intersects ``off_live_tick`` out so the reconciler builds them no ``loop_timer`` chain.
The "own low-frequency cron" their docstrings promised was never installed — leaving all
three with no driver at all, for as long as the box has been running.

This module is that driver, and it stays inside the worker's no-OS-scheduler contract: a
single self-rescheduling :func:`drive_off_live_tick_loops` job on the shared
:data:`~teatree.task_queues.LOOPS_QUEUE` (the machinery), seeded by
:func:`teatree.loops.timer_reconciler.ensure_maintenance_chains` at worker startup and
self-perpetuating after that, like its ``reconcile_timers`` and
``render_statusline`` siblings. Each fire starts the declared off-tick commands concurrently.
Each subprocess runs in its own process group with its own deadline.

It applies NO admission gate of its own: every tick command already gates on the single
enable verdict AND its own ``Loop.is_due`` ledger behind an in-flight ``LoopLease``, so a
masked or not-yet-due loop is a cheap SKIP and an at-least-once redelivery is a no-op — a
second gate here would be a drift-prone duplicate of theirs. The FLEET verdict IS
honoured, exactly as :func:`teatree.loops.timer_chains.loop_timer` honours it, because
this chain drives real work.

The wiring invariant is alarmed rather than merely documented:
:func:`teatree.loops.loop_staleness.driverless_loops` names any ``off_live_tick`` loop
that declares no ``off_tick_command`` — the state this module exists to make impossible.
"""

import datetime as dt
import logging
import sys
from concurrent.futures import ThreadPoolExecutor

from django.tasks import task
from django.utils import timezone

from teatree.core.models.loop import OFF_LIVE_TICK_WAKE_SECONDS
from teatree.loops.deadlined_tick import TickOutcome, run_deadlined_argv, tick_subprocess_env
from teatree.loops.enable_verdict import fleet_admits_work
from teatree.loops.timer_chains import DAILY_TICK_DEADLINE_SECONDS
from teatree.task_queues import LOOPS_QUEUE

logger = logging.getLogger(__name__)

#: The driver's own cadence. Far finer than the shortest off-live-tick loop cadence
#: (``directive_loop``'s hour), so a due loop waits at most this long, and cheap at that
#: rate because every tick command self-gates on its own ``Loop.is_due`` ledger and
#: returns SKIP without doing work.
DRIVE_INTERVAL_SECONDS = OFF_LIVE_TICK_WAKE_SECONDS

#: The DEFAULT per-command ceiling for one off-live-tick tick subprocess. These are the
#: heaviest passes in the codebase, so they get the daily-tick allowance rather than
#: :func:`~teatree.loops.timer_chains.compute_tick_deadline`'s 300 s — which is too short for
#: these passes and, if stretched with the cadence, would pin a scarce ``loops`` executor slot for hours.
#:
#: A loop may override it with ``MiniLoop.off_tick_deadline_seconds``, and ``dream`` does:
#: a shared value forced its 1800s IN-PASS budget and this 1800s external SIGKILL to be
#: EQUAL, leaving the pass no headroom to finish anything after its distiller. ``dream``
#: declares its own ceiling above its budget so the kill is a backstop; the other two
#: off-live-tick loops declare none and are unchanged (neither has ever reached this
#: deadline — every kill in the deploy's logs is ``dream``).
DEADLINE_SECONDS = DAILY_TICK_DEADLINE_SECONDS


def off_live_tick_commands() -> list[tuple[str, tuple[str, ...], float]]:
    """``(loop name, tick argv tail, deadline)`` for every off-live-tick loop with a driver.

    A loop that is ``off_live_tick`` and declares no ``off_tick_command`` is absent from
    this list AND from every other driver, so it can never tick — the driverless state
    :func:`teatree.loops.loop_staleness.driverless_loops` alarms on.

    The deadline is the loop's own ``off_tick_deadline_seconds`` when it declares one and
    :data:`DEADLINE_SECONDS` otherwise, resolved here so the driver body reads one list
    rather than walking the registry twice.
    """
    from teatree.loops.registry import iter_loops

    return [
        (loop.name, loop.off_tick_command, float(loop.off_tick_deadline_seconds or DEADLINE_SECONDS))
        for loop in iter_loops()
        if loop.off_live_tick and loop.off_tick_command
    ]


def _pending_drive() -> bool:
    from django.tasks import TaskResultStatus
    from django_tasks_db.models import DBTaskResult

    return DBTaskResult.objects.filter(
        task_path=drive_off_live_tick_loops.module_path, status=TaskResultStatus.READY
    ).exists()


def _drive(command: tuple[str, tuple[str, ...], float]) -> TickOutcome | None:
    name, argv_tail, deadline = command
    try:
        outcome = run_deadlined_argv(
            [sys.executable, "-m", "teatree", *argv_tail],
            label=f"off-live-tick loop {name!r}",
            deadline=deadline,
            env=tick_subprocess_env(deadline),
        )
    except Exception:
        logger.exception("off-live-tick driver: %r failed to run", name)
        return None
    if outcome["returncode"]:
        logger.warning("off-live-tick driver: %r exited %s — the loop did not tick", name, outcome["returncode"])
    return outcome


@task(queue_name=LOOPS_QUEUE)
def drive_off_live_tick_loops() -> dict[str, int]:
    """Re-schedule at its cadence, THEN run each off-live-tick loop's own tick command.

    Step 0 is the fleet verdict: a fire while the active preset admits nothing terminates
    the chain at its source rather than re-arming it, mirroring
    :func:`teatree.loops.timer_chains.loop_timer`. Then self-dedup (another pending fire
    already carries the chain), then successor-FIRST so a body fault cannot orphan
    it. A single command's failure is recorded and stepped over rather than aborting the
    remaining loops — recorded means COUNTED, so a command that ran and exited nonzero
    lands in ``failed`` rather than passing as a healthy drive. These counts are the only
    record an off-live-tick pass leaves, so an uncounted failure is an invisible one.
    """
    if not fleet_admits_work():
        return {"halted": 1}
    if _pending_drive():
        return {"deduped": 1}
    drive_off_live_tick_loops.using(run_after=timezone.now() + dt.timedelta(seconds=DRIVE_INTERVAL_SECONDS)).enqueue()

    commands = off_live_tick_commands()
    with ThreadPoolExecutor(max_workers=max(1, len(commands)), thread_name_prefix="off-live-tick") as executor:
        outcomes = list(executor.map(_drive, commands))
    return {
        "driven": sum(outcome is not None for outcome in outcomes),
        "timed_out": sum(outcome is not None and outcome["timed_out"] for outcome in outcomes),
        "failed": sum(outcome is None or bool(outcome["returncode"]) for outcome in outcomes),
    }


def ensure_off_live_tick_driver_chain() -> None:
    """Seed the driver chain head if absent — self-perpetuating after (worker startup)."""
    if not _pending_drive():
        drive_off_live_tick_loops.using(
            run_after=timezone.now() + dt.timedelta(seconds=DRIVE_INTERVAL_SECONDS)
        ).enqueue()

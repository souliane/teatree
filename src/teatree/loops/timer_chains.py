"""Self-rescheduling loop-timer chains — durable, crash-surviving loop cadence.

Replaces the in-memory beat with django-tasks ``run_after`` rows: exactly one
pending ``loop_timer(name)`` task per verdict-admitted :class:`Loop` row (the
membership :func:`teatree.loops.chain_membership.timer_chain_loop_names` computes) on the
dedicated ``loops`` queue is a durable timer that survives a crash — the DB row IS the
scheduled fire. When a worker executor drains it (its ``run_after`` has elapsed)
the task runs a five-step body that re-schedules its own successor BEFORE doing
the tick work, so a crash mid-tick always leaves a queued successor and the chain
never stalls.

The tick body is gated by the FLEET verdict (step 0): a fire while the active preset
admits zero loops returns immediately without re-enqueueing a successor, so switching to
a stopping posture terminates the chain at its source (not only at the worker supervisor).
When the fleet admits work the five fixed steps run:

Step 1 — successor-first re-enqueue: schedule the next timer BEFORE the dedup and
before running the tick, so neither a crash during the tick nor a collapse into another
fire can leave the loop with nothing queued (crash-safe). A pending READY successor is
already that guarantee and gets no second row. The
``run_after`` is floored at ``now + IDLE_POLL_FLOOR_SECONDS``: an already-due
successor scheduled at ``now`` is immediately READY, so a second ``loops`` executor
claims it and spawns a duplicate tick subprocess while this one is still in flight —
the floor holds the successor back until this tick has moved the anchor. A future
interval/daily slot beyond the floor still fires at that slot; step 5 refines the
successor to the precise next slot once the tick's CAS moves the anchor.

Step 2 — self-dedup: a pending ``loop_timer`` for the same loop already carries the
chain, OR a LIVE concurrently-RUNNING duplicate claimed earlier outranks this fire, so
this one stops (collapses duplicates to one — the "exactly one live timer per loop"
invariant self-heals; the claim-time-then-id order lets exactly one of two racing RUNNING
timers proceed). A RUNNING row past its tick deadline is a corpse and never outranks anything:
deferring to a dead worker is how a chain was dropped while its loop kept a recent
anchor and read healthy.

Step 3 — admission check: the unified enabled+due+reachable verdict
(:func:`teatree.loops.loop_table.admitted_loop_names`). A held/disabled/not-due loop
is a free no-op; its successor is refined to a polling floor so it never busy-spins.

Step 4 — deadlined subprocess tick: the tick runs as its OWN process group
subprocess (``python -m teatree loops_tick --loop <name>``) with a hard deadline —
300 s for an interval loop faster than hourly unless
:data:`TICK_DEADLINE_OVERRIDES_SECONDS` gives that loop a longer one, the dedicated
:data:`DAILY_TICK_DEADLINE_SECONDS` for a ``daily_at`` loop or one that fires every hour
or slower; on expiry the whole group
is killed, so a hung tick occupies one executor slot for at most the deadline and every
other loop keeps firing. A tick killed at its deadline already consumed its cadence
anchor, so its work is lost until the next slot — that is escalated LOUDLY via a durable
``DeferredQuestion``, never left behind a silent warning. Consecutive kills are counted on
the row and :func:`deadline_kill_wait_seconds` turns the count into the successor's wait: a
bulk loop backs off exponentially, so a tick that cannot finish stops re-claiming a shared
``loops`` executor on every slot; a control loop (:data:`CONTROL_LOOP_NAMES`) holds only its
own reserved executor and is retried on its cadence. The first tick that completes resets the count.

Step 5 — post-tick refinement: after the tick's CAS bumps ``Loop.last_run_at``, the
successor's ``run_after`` is recomputed from the fresh anchor and pushed out to the
precise next slot. When the anchor did NOT move (a faulted tick — a crash before the
CAS, a connector outage, a lost lease), a still-"due" loop would recompute to ``now``
and re-spawn a full Django subprocess every few seconds, unbounded, for the fault's
duration; instead the successor is floored to the idle poll, so a fault costs one
poll per floor interval, never a subprocess hot-refire storm.

Idempotency is inherited: at-least-once delivery from django-tasks means a
``loop_timer`` can fire twice; the per-loop tick's ``mark_run_if_unchanged`` CAS
makes the redelivered run a no-op, and step 1's self-dedup collapses redundant
successors, so a double delivery never doubles the chain.
"""

import datetime as dt
import logging
import uuid
from typing import TYPE_CHECKING, TypedDict

from django.tasks import task
from django.utils import timezone

from teatree.loops.deadlined_tick import run_deadlined_tick
from teatree.loops.enable_verdict import fleet_admits_work
from teatree.task_queues import LOOPS_QUEUE, RESERVED_LOOPS_QUEUE

if TYPE_CHECKING:
    from django_tasks_db.models import DBTaskResult

    from teatree.core.models import Loop

logger = logging.getLogger(__name__)


class TimerResult(TypedDict, total=False):
    """One ``loop_timer`` fire's outcome — the branch taken plus any tick result."""

    loop: str
    action: str
    timed_out: bool
    returncode: int | None


#: The loops that steer the factory: each has a reserved executor and is never backed off; any other loop is bulk.
CONTROL_LOOP_NAMES = frozenset({"dispatch", "inbox", "resource_pressure", "review", "ship"})


def loop_timer_queue(name: str) -> str:
    """Route control-loop timers away from the shared loop pool."""
    return RESERVED_LOOPS_QUEUE if name in CONTROL_LOOP_NAMES else LOOPS_QUEUE


def loop_executor_queues(shared: int) -> tuple[str, ...]:
    """The loop executors a worker runs: *shared* bulk ones, plus one reserved per control loop."""
    return (LOOPS_QUEUE,) * shared + (RESERVED_LOOPS_QUEUE,) * len(CONTROL_LOOP_NAMES)


#: A cadence-less (every-tick) loop has no interval, so its successor polls on this
#: floor rather than busy-spinning.
CADENCE_LESS_POLL_FLOOR_SECONDS = 60

#: A held/disabled/not-yet-due loop's successor is floored here so an idle chain
#: polls at a sane cadence instead of re-firing immediately.
IDLE_POLL_FLOOR_SECONDS = 60

TICK_DEADLINE_SECONDS = 300.0
DAILY_TICK_DEADLINE_SECONDS = 1800.0
#: A loop whose normal tick outlasts the flat deadline: ``ship`` runs about 250 s per tick, and
#: ``issue_implementer`` runs the recovery sweeps before its scan, which outlast 300 s on a loaded box.
TICK_DEADLINE_OVERRIDES_SECONDS: dict[str, float] = {"ship": 900.0, "issue_implementer": 900.0}
#: A cadence this long means rare, heavy work (a reference-DB refresh, a board reconcile): the daily allowance.
SLOW_CADENCE_SECONDS = 3600.0


#: The ceiling on a bulk loop's :func:`deadline_kill_wait_seconds`, so one that recovers is retried within the hour.
MAX_DEADLINE_BACKOFF_SECONDS = 3600.0


def _loop_timer_path() -> str:
    """The dotted ``task_path`` django-tasks stores for :func:`loop_timer` rows."""
    return loop_timer.module_path


def _timers_for(name: str, *, status: str) -> "list[DBTaskResult]":
    """The ``loop_timer`` DBTaskResult rows for *name* in *status*.

    The DB pre-filters on ``task_path`` + ``status`` (small — at most a few timer
    rows per loop) and the loop-name match is done in Python against the stored
    ``args`` list, so the query stays backend-agnostic (no JSONField array-index
    lookup) and still exact.
    """
    from django_tasks_db.models import DBTaskResult

    rows = DBTaskResult.objects.filter(task_path=_loop_timer_path(), status=status)
    return [row for row in rows if row.args_kwargs.get("args") == [name]]


def pending_loop_timers(name: str) -> "list[DBTaskResult]":
    """READY (queued, not yet claimed) ``loop_timer`` rows for *name*."""
    from django.tasks import TaskResultStatus

    return _timers_for(name, status=TaskResultStatus.READY)


def running_loop_timers(name: str) -> "list[DBTaskResult]":
    """RUNNING (claimed, executing) ``loop_timer`` rows for *name*."""
    from django.tasks import TaskResultStatus

    return _timers_for(name, status=TaskResultStatus.RUNNING)


def _live_loop_timers(name: str) -> "list[DBTaskResult]":
    """READY-or-RUNNING ``loop_timer`` rows for *name* in ONE query.

    Step 1's self-dedup needs both the queued successor (READY) and any concurrent
    duplicate (RUNNING); fetching them together keeps the hot path at a single DB
    round-trip instead of two.
    """
    from django.tasks import TaskResultStatus
    from django_tasks_db.models import DBTaskResult

    rows = DBTaskResult.objects.filter(
        task_path=_loop_timer_path(), status__in=[TaskResultStatus.READY, TaskResultStatus.RUNNING]
    )
    return [row for row in rows if row.args_kwargs.get("args") == [name]]


def enqueue_loop_timer(name: str, *, run_after: dt.datetime) -> None:
    """Queue one ``loop_timer(name)`` timer on the ``loops`` queue at *run_after*."""
    loop_timer.using(queue_name=loop_timer_queue(name), run_after=run_after).enqueue(name)


def refine_successor(name: str, *, run_after: dt.datetime) -> None:
    """Push the pending successor timer(s) for *name* out to *run_after*.

    A direct ``run_after`` update on the READY rows — the post-tick cadence
    refinement (and the idle-poll floor for a skipped loop). A no-op when no
    successor is pending (the successor-first enqueue guarantees one under normal
    flow).
    """
    from django.tasks import TaskResultStatus
    from django_tasks_db.models import DBTaskResult

    ids = [row.id for row in _timers_for(name, status=TaskResultStatus.READY)]
    if ids:
        DBTaskResult.objects.filter(id__in=ids).update(run_after=run_after)


def compute_successor_run_after(row: "Loop", now: dt.datetime) -> dt.datetime:
    """When *row*'s next timer should fire — the conservative, crash-safe cadence.

    A future interval anchor or daily slot fires at that slot; a due/overdue
    interval loop, a never-run interval chain head and a daily loop that has not
    run since today's passed slot all fire now; a cadence-less
    (no interval, no daily) loop polls on the 60 s floor so it never busy-spins.
    """
    nxt = row.next_run_at(now)
    if nxt is not None and nxt > now:
        return nxt
    if row.delay_seconds is None and row.daily_at is None:
        return now + dt.timedelta(seconds=CADENCE_LESS_POLL_FLOOR_SECONDS)
    return now


def _idle_successor_run_after(row: "Loop", now: dt.datetime) -> dt.datetime:
    """The successor cadence floored at ``now + IDLE_POLL_FLOOR_SECONDS``.

    A not-yet-due loop keeps its future slot; any already-due successor (a skipped
    held/disabled loop, the crash-safety successor of step 2, or a faulted tick whose
    anchor did NOT move in step 5) is floored so the chain polls rather than
    re-firing immediately — the single guard against an unbounded subprocess
    hot-refire when a loop stays "due".
    """
    return max(compute_successor_run_after(row, now), now + dt.timedelta(seconds=IDLE_POLL_FLOOR_SECONDS))


def compute_tick_deadline(row: "Loop") -> float:
    if row.daily_at is not None or (row.delay_seconds or 0) >= SLOW_CADENCE_SECONDS:
        base = DAILY_TICK_DEADLINE_SECONDS
    else:
        base = TICK_DEADLINE_SECONDS
    return max(base, TICK_DEADLINE_OVERRIDES_SECONDS.get(row.name, base))


def deadline_kill_wait_seconds(row: "Loop", kills: int) -> float:
    """How long *row* waits before its next fire after *kills* deadline kills in a row.

    A control loop holds only its own reserved executor, so it is retried on its cadence.
    A bulk loop waits ``deadline x 2^(kills-1)``: re-firing on its cadence would hold a
    shared ``loops`` executor for its whole deadline on every slot.
    """
    if row.name in CONTROL_LOOP_NAMES:
        return float(max(row.delay_seconds or CADENCE_LESS_POLL_FLOOR_SECONDS, IDLE_POLL_FLOOR_SECONDS))
    return min(MAX_DEADLINE_BACKOFF_SECONDS, compute_tick_deadline(row) * 2 ** max(0, kills - 1))


def _escalate_tick_timeout(name: str, *, deadline: float) -> None:
    """Record a durable escalation when a tick was SIGKILLed at its deadline, once per loop.

    A killed tick already consumed its cadence anchor (claimed BEFORE the scan in
    daily loop, a full 24 h, repeatable forever. That is exactly the "never silently
    freeze" invariant: the timeout must surface loudly, not sit behind a lone
    ``logger.warning``. Deduped through the sanctioned ``dedupe_marker`` seam, which
    collapses only OPEN (unanswered, undismissed) escalations — so a repeatedly-timing-
    out loop escalates once WHILE the question is pending, but a NEW timeout AFTER the
    user has answered/dismissed the last one re-escalates rather than being masked
    forever by the resolved row.
    """
    from teatree.core.models.deferred_question import DeferredQuestion

    marker = f"loop-tick-timeout loop={name}"
    question = (
        f"Loop {name!r} tick exceeded its {deadline:.0f}s deadline and was killed; its cadence "
        "anchor was already consumed, so this run's work is lost until the next slot. Investigate why the "
        "tick hangs, or move the loop to an hourly or slower cadence, which allows 30 minutes — how should it proceed?"
    )
    DeferredQuestion.record(question, session_id="", dedupe_marker=marker)


def _loop_admitted(name: str, now: dt.datetime) -> bool:
    """Whether *name* passes the unified enabled+due+reachable verdict right now.

    Reuses :func:`teatree.loops.loop_table.admitted_loop_names` scoped to the one
    loop, so the timer chain's admission can never drift from the tick's.
    """
    from teatree.loops.loop_table import admitted_loop_names

    return name in admitted_loop_names(now, only=name)


def _claimed_earlier(claim: tuple[dt.datetime | None, str], mine: tuple[dt.datetime | None, str]) -> bool:
    (started_at, row_id), (my_started_at, me) = claim, mine
    if started_at is None or my_started_at is None:
        return row_id < me
    return (started_at, row_id) < (my_started_at, me)


def _outranked_by_running(
    running: "list[DBTaskResult]", *, my_id: str | uuid.UUID, loop_row: "Loop", now: dt.datetime
) -> bool:
    """Whether any LIVE running duplicate was claimed earlier than this fire (id breaks tied or unknown claims).

    Both this fire AND a concurrent duplicate are RUNNING rows; excluding this fire's
    own row, the earliest-claimed running timer survives and every other one dedups — so a
    slow anchor CAS that let a second executor claim a duplicate can no longer run two
    concurrent ticks (the READY-only self-dedup missed this). Exactly one winner: only
    claims strictly earlier than mine count, so the earliest fire sees none. A lower random
    id alone must not let a newer fire tick beside an older live timer, so ``started_at``
    ranks first; the id decides equal claims and any pair where either claim time is
    unknown. Ids are normalized to the dashed-hex form so ``<`` is a stable total order
    regardless of the raw id spelling.

    A row past its tick deadline is a CORPSE, not a duplicate: its worker died holding
    it, so it will never reach the successor enqueue, and deferring to it hands the chain
    to something that cannot carry it. Corpses are disqualified through
    :func:`~teatree.loops.schedule_liveness.is_stranded` — the one predicate the reaper
    and the liveness alarm already share, so all three agree on which rows are dead.
    """
    from django_tasks_db.models import normalize_uuid

    from teatree.loops.schedule_liveness import is_stranded

    me = normalize_uuid(my_id)
    mine = (next((row.started_at for row in running if normalize_uuid(row.id) == me), None), me)
    live = (row for row in running if not is_stranded(row, loop_row, now))
    return any(_claimed_earlier((row.started_at, normalize_uuid(row.id)), mine) for row in live)


@task(queue_name=LOOPS_QUEUE, takes_context=True)
def loop_timer(context: object, name: str) -> TimerResult:
    """One self-rescheduling loop-timer fire — the five-step tick body.

    See the module docstring for the step-by-step contract. The running row is
    already RUNNING (the worker claimed it before calling); step 1 dedups against a
    READY successor AND against any concurrently-RUNNING duplicate, excluding this
    fire's own id (``context.task_result.id``) so exactly one of two racing timers
    proceeds and the other collapses.
    """
    from django.tasks import TaskResultStatus

    from teatree.core.models import Loop

    now = timezone.now()
    my_id = context.task_result.id  # ty: ignore[unresolved-attribute]  # django-tasks TaskContext

    # (0) fleet verdict — the active preset admits nothing, so terminate the chain at its
    # source: do NOT re-enqueue a successor. The worker supervisor also quiesces on it, but
    # honouring it here means a timer claimed just before the switch cannot perpetuate the
    # chain, and neither can a stray inline drain of a loops-queue row.
    if not fleet_admits_work(now):
        return {"loop": name, "action": "halted"}

    live = _live_loop_timers(name)
    pending = [row for row in live if row.status == TaskResultStatus.READY]
    running = [row for row in live if row.status == TaskResultStatus.RUNNING]

    row = Loop.objects.filter(name=name).first()
    if row is None:
        # The loop was deleted; do not re-chain (the reconciler prunes stragglers).
        return {"loop": name, "action": "unknown"}

    # (1) successor-first re-enqueue — crash-safe, BEFORE the dedup and before any tick
    # work. Floored so an already-due successor at ``now`` cannot be claimed by a second
    # executor and run a duplicate tick subprocess while this tick is still in flight.
    # It precedes the dedup because collapsing into another fire is a BET that the other
    # fire will carry the chain, and a fire that returns before enqueuing a successor
    # loses that bet silently — the loop keeps a recent anchor and never fires again.
    # A READY successor is already the guarantee, so it needs no second row.
    if not pending:
        enqueue_loop_timer(name, run_after=_idle_successor_run_after(row, now))

    # (2) self-dedup — a queued (READY) successor OR an earlier-claimed LIVE concurrent RUNNING
    # duplicate already carries the chain, and this fire has guaranteed one either way.
    if pending or _outranked_by_running(running, my_id=my_id, loop_row=row, now=now):
        return {"loop": name, "action": "deduped"}

    # (3) admission — a held/disabled/not-due loop is a free no-op.
    if not _loop_admitted(name, now):
        refine_successor(name, run_after=_idle_successor_run_after(row, now))
        return {"loop": name, "action": "skipped"}

    # (4) deadlined subprocess tick in its own process group.
    deadline = compute_tick_deadline(row)
    outcome = run_deadlined_tick(name, deadline=deadline)
    if outcome["timed_out"]:
        # The killed tick already consumed its anchor, so its work is lost until the
        # next slot (a full 24 h for a daily loop). Surface it loudly, never silent.
        kills = Loop.objects.record_deadline_kill(name)
        _escalate_tick_timeout(name, deadline=deadline)
        wait = dt.timedelta(seconds=deadline_kill_wait_seconds(row, kills))
        refine_successor(name, run_after=timezone.now() + wait)
        return {"loop": name, "action": "ticked", "timed_out": True, "returncode": None}
    Loop.objects.clear_deadline_kills(name)
    if outcome["returncode"]:
        # The chain survives a failing tick by design; without this the only record of
        # a loop failing every slot is a return value no health surface reads.
        logger.warning("loop_timer %r tick exited %s — the loop did not do its work", name, outcome["returncode"])

    # (5) post-tick refinement. A faulted tick (crash before the CAS, connector
    # outage, lost lease) leaves the anchor unmoved, so the loop is still "due" and
    # ``compute_successor_run_after`` would return ``now`` — an unbounded subprocess
    # hot-refire. Fall back to the idle floor when the anchor did NOT advance.
    fresh = Loop.objects.filter(name=name).first()
    if fresh is not None:
        anchor_advanced = fresh.last_run_at != row.last_run_at
        successor = compute_successor_run_after if anchor_advanced else _idle_successor_run_after
        refine_successor(name, run_after=successor(fresh, timezone.now()))

    return {
        "loop": name,
        "action": "ticked",
        "timed_out": False,
        "returncode": outcome["returncode"],
    }

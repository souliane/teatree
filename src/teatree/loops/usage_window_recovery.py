"""The self-rescheduling usage-window re-arm chain — idle auto-recovery.

When a Claude usage window empties, ``teatree.agents.usage_window`` PARKS the affected
tasks (a :class:`~teatree.core.models.UsageWindowState` row per lane + a ``not_before`` on
each task) instead of failing them and going idle forever. This module is the re-arm arm:
a single self-rescheduling ``usage_window_recovery`` loop-timer job on the existing
``LOOPS_QUEUE`` (the existing loop-timer machinery, NO OS cron) that, at reset or on verified health,
CLEARS the window, RELEASES the parked tasks, PUMPS the loop so they get re-claimed, and
posts ONE Slack line. It is the deterministic, zero-inference twin of the loop-timer /
maintenance chains (``reconcile_timers`` / ``prune_task_results``): the re-arm decision is
time-based for ordinary windows (``resets_at`` has passed), with an early clear when a
routed account has a verified healthy reading. A released task that re-hits the limit re-parks.

Seeded by ``ensure_maintenance_chains`` at worker startup and self-perpetuating after
that.

Harness-limited (NOT teatree-fixable, stated plainly): this re-arms the WORKER / DB loop
plane. Resuming the interactive orchestrator SESSION's conversation, or auto-resuming the
Claude Code harness's own session, at reset is outside teatree — there is no supported API
to inject a prompt into a live interactive session. The mitigation is architectural: keep
moving loop ownership to this worker/DB plane so the interactive session is optional.
"""

import datetime as dt
import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from django.db.models import F, OuterRef, Q, Subquery
from django.tasks import task
from django.utils import timezone

from teatree.agents.credential_policy import clear_stale_exhaustion_window
from teatree.agents.harness_dispatch import another_lane_can_dispatch
from teatree.agents.usage_window import release_paid_order_parks, release_personal_parks, release_pool_held_parks
from teatree.core.models import ModeOverride
from teatree.credential_recovery import release_recovered_accounts
from teatree.paid_gate import reread_logins
from teatree.task_queues import LOOPS_QUEUE

if TYPE_CHECKING:
    from teatree.core.models import UsageWindowState

logger = logging.getLogger(__name__)

#: While a window is still parked the chain polls at this cadence so recovery lands within
#: ~a minute of the reset; when no window is active it idles at the slower keepalive cadence
#: (still alive to pick up a fresh park).
ACTIVE_POLL_SECONDS = 60
IDLE_KEEPALIVE_SECONDS = 300


@dataclass(frozen=True)
class RecoveryOutcome:
    """What one recovery pass did — the cleared window pks and the released-task count."""

    cleared: list[int] = field(default_factory=list)
    released: int = 0


def recover_windows(now: dt.datetime) -> RecoveryOutcome:
    """Clear due windows and stale exhaustion windows; release + pump + notify if any cleared.

    A window clears at its reset or after a routed account reads healthy; a null-reset
    API-credit window never clears here. A still-parked window's ``probe_count`` is bumped. When at
    least one window cleared, the parked tasks whose gate has elapsed are released
    (``not_before`` nulled → immediately claimable), the loops are pumped so they re-claim,
    and ONE Slack line is posted.
    """
    from teatree.core.models import UsageWindowState

    active = list(UsageWindowState.objects.active())
    cleared: list[int] = []
    early_released = 0
    still_down: list[int] = []
    for window in active:
        if window.should_clear(now):
            window.clear(now)
            cleared.append(window.pk)
        elif (released := clear_stale_exhaustion_window(window, scope=None, now=now)) is not None:
            cleared.append(window.pk)
            early_released += released
        else:
            still_down.append(window.pk)
    if still_down:
        UsageWindowState.objects.filter(pk__in=still_down).update(probe_count=F("probe_count") + 1)
    reread_logins(now)
    release_recovered_accounts(now)
    personal_released = release_personal_parks(now)
    pool_released = release_pool_held_parks(now)
    paid_released = release_paid_order_parks(now)
    mode_recovered = _clear_outage_with_an_available_lane(active)
    if not cleared and not pool_released and not paid_released and not mode_recovered:
        if personal_released:
            _wake_loops(now)
        return RecoveryOutcome(released=personal_released)

    released = early_released + _release_parked_tasks(now) + pool_released + paid_released + personal_released
    _clear_auto_engaged_token_outage()
    _wake_loops(now)
    if cleared:
        _notify_recovered(cleared_pks=cleared, released=released, now=now)
    logger.info("usage_window_recovery: cleared %s window(s), released %s parked task(s)", len(cleared), released)
    return RecoveryOutcome(cleared=cleared, released=released)


def _clear_outage_with_an_available_lane(windows: list["UsageWindowState"]) -> bool:
    try:
        if ModeOverride.objects.current() is None:
            return False
        lanes = {window.lane for window in windows} or {""}
        if any(another_lane_can_dispatch(lane) for lane in lanes):
            return ModeOverride.objects.clear_auto_engaged_token_outage()
    except Exception:
        logger.debug("could not recover the automatic token-outage mode from route health", exc_info=True)
    return False


def _clear_auto_engaged_token_outage() -> None:
    """Clear a low-token override this system auto-engaged on the park.

    Best-effort — a user override is never touched, and a failure here must never
    break usage-window recovery.
    """
    try:
        ModeOverride.objects.clear_auto_engaged_token_outage()
    except Exception:
        logger.debug("low-token auto-engage clear failed during recovery", exc_info=True)


def _release_parked_tasks(now: dt.datetime) -> int:
    """Null the ``not_before`` of PENDING tasks whose park gate has elapsed. Returns the count.

    A parked task with ``not_before <= now`` is already claimable; nulling it makes the
    release explicit and immediate (and gives the notify a meaningful count). A task still
    parked behind a not-yet-due window (``not_before`` in the future) is untouched.
    """
    from teatree.core.models import OPERATOR_PAUSED_PREFIX, Task, TaskAttempt

    latest_error = TaskAttempt.objects.effective().filter(task_id=OuterRef("pk")).order_by("-pk").values("error")[:1]

    return (
        Task.objects.filter(
            status=Task.Status.PENDING,
            not_before__isnull=False,
            not_before__lte=now,
        )
        .annotate(latest_error=Subquery(latest_error))
        .filter(Q(latest_error__isnull=True) | ~Q(latest_error__startswith=OPERATOR_PAUSED_PREFIX))
        .update(not_before=None)
    )


def _wake_loops(now: dt.datetime) -> None:
    """Pump every verdict-admitted loop's timer to fire now so the released tasks get re-claimed.

    Best-effort — a pump failure must never break recovery; the released tasks are picked up
    on the next ordinary loop tick regardless (the idle poll floor caps the latency).
    """
    try:
        from teatree.loops.chain_membership import timer_chain_loop_names
        from teatree.loops.timer_chains import refine_successor

        for name in timer_chain_loop_names():
            refine_successor(name, run_after=now)
    except Exception:
        logger.debug("usage_window_recovery loop pump failed", exc_info=True)


def _notify_recovered(*, cleared_pks: list[int], released: int, now: dt.datetime) -> None:
    """Post ONE bot→user Slack line that the window(s) recovered — no-op-safe, never raises.

    Silent when the clear RELEASED NOTHING. The line's whole claim is "resumed the loop", so
    with zero released tasks it reports a state change the owner cannot act on and did not
    lose anything to. That is the shape every message in the observed flood had (313 windows,
    315 DMs, ``released 0`` on every one): whatever re-opens a window in a tight loop, an
    owner DM per cycle is noise. The INFO log below still records every clear for audit.
    """
    from teatree.core.modelkit.notify_policy import NotifyAudience
    from teatree.core.notify import NotifyKind, notify_user

    if released == 0:
        return
    key = "usage_window_recovered:" + "-".join(str(pk) for pk in sorted(cleared_pks))
    text = (
        f"Usage window restored {now:%H:%M} — cleared {len(cleared_pks)} window(s), "
        f"released {released} parked task(s), resumed the loop."
    )
    try:
        notify_user(text, kind=NotifyKind.INFO, idempotency_key=key, audience=NotifyAudience.ADMIN_ESCALATION)
    except Exception:
        logger.debug("usage_window_recovery notify failed for key=%s", key, exc_info=True)


def _pending_recovery() -> bool:
    from django.tasks import TaskResultStatus
    from django_tasks_db.models import DBTaskResult

    return DBTaskResult.objects.filter(
        task_path=usage_window_recovery.module_path,
        status=TaskResultStatus.READY,
    ).exists()


def _next_fire(now: dt.datetime) -> dt.datetime:
    """The next recovery fire — fast poll while a window is parked, slow keepalive otherwise."""
    from teatree.core.models import UsageWindowState

    cadence = ACTIVE_POLL_SECONDS if UsageWindowState.objects.active().exists() else IDLE_KEEPALIVE_SECONDS
    return now + dt.timedelta(seconds=cadence)


def _refine_successor(run_after: dt.datetime) -> None:
    """Push the queued successor out to *run_after* — the post-body cadence refinement."""
    from django.tasks import TaskResultStatus
    from django_tasks_db.models import DBTaskResult

    DBTaskResult.objects.filter(task_path=usage_window_recovery.module_path, status=TaskResultStatus.READY).update(
        run_after=run_after
    )


@task(queue_name=LOOPS_QUEUE)
def usage_window_recovery() -> dict[str, int]:
    """One recovery fire: clear due windows, then re-schedule this chain.

    Self-dedups first (another pending recovery carries the chain), mirroring the
    ``reconcile_timers`` contract, so an at-least-once redelivery collapses to one.

    Successor-FIRST, exactly as :func:`~teatree.loops.timer_chains.loop_timer` chains: the
    recovery body writes to several tables and a raise there would otherwise end the chain
    for good, leaving every parked task parked with nothing left to re-arm it.
    """
    if _pending_recovery():
        return {"deduped": 1}
    now = timezone.now()
    usage_window_recovery.using(run_after=_next_fire(now)).enqueue()
    outcome = recover_windows(now)
    _refine_successor(_next_fire(timezone.now()))
    return {"cleared": len(outcome.cleared), "released": outcome.released}


def ensure_usage_window_recovery_chain() -> None:
    """Seed the recovery chain head if absent — self-perpetuating after that (worker startup)."""
    if not _pending_recovery():
        usage_window_recovery.using(run_after=timezone.now() + dt.timedelta(seconds=ACTIVE_POLL_SECONDS)).enqueue()

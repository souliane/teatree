"""Park-not-fail + admission guard for an exhausted Claude usage window.

When a agent dispatch hits a usage-window limit (the ~5h rolling session limit or the
7-day weekly limit), the task is parked rather than failed, so the headless plane
resumes by itself:

- :func:`park_task_on_limit` records a :class:`~teatree.core.models.UsageWindowState` for
    the lane and PARKS the task (returns it to the queue with ``not_before`` at the window's
    re-arm instant) instead of failing it. The self-rescheduling
    ``teatree.loops.usage_window_recovery`` chain clears the window + releases the parked
    tasks at reset.
- :func:`maybe_park_for_active_window` is the admission guard: while an uncleared window
    covers a dispatch's lane, further LLM dispatches on that lane are parked the same way
    rather than burning attempts that will 429.

This module owns the ``LimitCause`` → horizon resolution (it imports ``teatree.llm``);
the domain model stays llm-free and only persists the resolved instant.
"""

import logging
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from django.db import transaction
from django.db.models.functions import Coalesce
from django.utils import timezone

from teatree.agents.credential_owner import another_pool_login_serves, instance_window_over, signer_owner
from teatree.agents.credential_policy import (
    ALL_ACCOUNTS_EXHAUSTED_CAUSE,
    EXHAUSTION_CAUSES,
    SignerRefusal,
    SubscriptionFallback,
)
from teatree.agents.harness_dispatch import another_lane_can_dispatch, paid_route_usable
from teatree.agents.login_outage_alert import announce_every_login_out, announce_paid_order_stuck
from teatree.agents.operator_pause_notice import announce_operator_pause, is_operator_pause
from teatree.agents.usage_window_signal import (
    _NO_SIGNAL,
    _PROVIDER_PARK,
    ELAPSED_RESET_GRACE,
    LimitSignal,
    ParkOptions,
    _future_park_instant,
    _reported_reset,
    effective_resets_at,
)
from teatree.core.factory.access_failure import announce_park
from teatree.core.modelkit.notify_policy import NotifyAudience
from teatree.core.modelkit.phases import is_coordinating
from teatree.core.models import LIMIT_PARKED_PREFIX, ModeOverride, Task, TaskAttempt, UsageWindowState
from teatree.core.models.checkout_exit import attest_checkout_on_park
from teatree.core.models.task_claim_identity import locked_run_task
from teatree.core.models.usage_window_state import OWN_LOGINS_PARK_MARK
from teatree.core.notify import NotifyKind, notify_user
from teatree.credential_config import AllTokensExhaustedError, TokenKind
from teatree.credential_health import SourceHealth, source_health
from teatree.credential_inventory import CredentialIdle
from teatree.credential_recovery import set_login_aside_and_reselect
from teatree.llm.anthropic_limits import METERED_KEY_REFUSAL_CAUSES, SUBSCRIPTION_LIMIT_CAUSES, LimitCause, LimitMatch
from teatree.paid_gate import paid_verdict
from teatree.utils.secrets import AccountPool

if TYPE_CHECKING:
    from teatree.agents.attempt_recorder import AttemptUsage

logger = logging.getLogger(__name__)

__all__ = [
    "ELAPSED_RESET_GRACE",
    "POOL_HELD_BACKSTOP",
    "LimitSignal",
    "ParkOptions",
    "effective_resets_at",
    "maybe_park_for_active_window",
    "park_or_rotate_on_limit",
    "park_task_on_all_exhausted",
    "park_task_on_limit",
    "pool_held_park",
    "record_park",
    "release_paid_order_parks",
    "release_personal_parks",
    "release_pool_held_parks",
]


def pool_held_park(kind: TokenKind) -> str:
    return f"{LIMIT_PARKED_PREFIX}every {kind.value} credential of the pool is set aside with no reset"


def _own_logins_park(reason: str) -> str:
    return f"{reason}{OWN_LOGINS_PARK_MARK}"


#: Only a ceiling: the recovery chain releases the park as soon as one credential is offered again.
POOL_HELD_BACKSTOP = timedelta(days=1)

_ALL_EXHAUSTED = f"{LIMIT_PARKED_PREFIX}all configured subscription accounts exhausted — auto-resume at reset"


def _park_on_own_logins(
    task: Task, *, reason: str, resets_at: datetime | None, moment: datetime, signal: LimitSignal
) -> TaskAttempt:
    """Park only *task*: a limit on a person's own logins writes no instance lane, preset, pick or notice."""
    not_before = moment + POOL_HELD_BACKSTOP if resets_at is None else _future_park_instant(resets_at, moment)
    logger.warning("Task %s parked on its person's own logins until %s: %s", task.pk, not_before.isoformat(), reason)
    return record_park(
        task,
        reason=_own_logins_park(reason),
        not_before=not_before,
        usage=signal.usage,
        options=ParkOptions(provider_refused=False, pool=signal.pool),
    )


def _park_instant(task: Task, *, lane: str, cause: str, reset: datetime, moment: datetime) -> datetime:
    """*moment* when the next dispatch would ride another lane instead, else *reset*.

    The owner's own message never waits out a window another lane can serve: the window stays recorded,
    so the route of the next dispatch skips the spent lane.

    A spent plan with a usable paid lane is a rotation rather than a quiesce: the task goes
    back on the queue immediately and the very next tick dispatches it on the paid order — the
    rows this reads were written a moment ago. Mid-run failover is impossible (a limit arrives
    on the terminal ``ResultMessage``, when the session is already over), which is why this is a
    requeue and not a swap. Every other shape — a login with room, a transient throttle, no
    usable paid lane — keeps the park at the window's own re-arm instant.
    """
    if _coordinator_has_open_lane(task, lane):
        return moment
    if lane != TaskAttempt.Lane.SUBSCRIPTION or cause not in EXHAUSTION_CAUSES:
        return reset
    return moment if paid_route_usable(task) else reset


def park_task_on_limit(
    task: Task,
    match: LimitMatch,
    *,
    lane: str,
    now: datetime | None = None,
    signal: LimitSignal = _NO_SIGNAL,
) -> TaskAttempt | None:
    """Park *task* behind the exhausted window instead of failing it — or ``None``.

     Returns ``None`` (so the caller records a terminal FAILED) when the cause has no
     time-based recovery (API-credit exhaustion). When it parks, it records the lane's
     :class:`UsageWindowState`, records a distinct ``limit_parked:`` :class:`TaskAttempt`,
     and returns the task to the queue PENDING with
     ``not_before`` at the window's re-arm instant. ``signal.usage`` carries the spend the SDK
     reported on the SAME result that triggered this park — pass it whenever a turn ran;
    leave the default ``LimitSignal()`` only when this park is genuinely pre-dispatch
     (nothing billed yet).
    """
    moment = now or timezone.now()
    reset = effective_resets_at(match.cause, _reported_reset(match, signal), moment)
    if reset is None:
        return None
    # The SDK's own ``resets_at`` can arrive already elapsed (processing delay, clock skew),
    # which would write a window the recovery chain clears immediately — same self-clearing
    # class the all-exhausted path guards. Clamp here too so BOTH writers are covered.
    reset = _future_park_instant(reset, moment)
    reason = f"{LIMIT_PARKED_PREFIX}{match.as_reason()}"
    if signer_owner(task, signal.pool):
        return _park_on_own_logins(task, reason=reason, resets_at=reset, moment=moment, signal=signal)
    window = UsageWindowState.record_limit(lane=lane, cause=match.cause.value, resets_at=reset, now=moment)
    # Auto-engage the low-token preset for the parked window's tenure
    # (enabled by default; never overwrites a live user override). Fail-soft — a park
    # must never depend on the preset layer.
    if match.cause not in METERED_KEY_REFUSAL_CAUSES:
        _auto_engage_token_outage(reset, lane=lane)
    if match.cause is LimitCause.PROVIDER_BUDGET:
        _alert_owner_of_budget_park(window, match, reset=reset)
    not_before = _park_instant(task, lane=lane, cause=match.cause.value, reset=reset, moment=moment)
    logger.warning(
        "Task %s parked behind an exhausted usage window (%s, lane=%r) until %s",
        task.pk,
        match.cause.value,
        lane or "ambient",
        not_before.isoformat(),
    )
    return record_park(task, reason=reason, not_before=not_before, usage=signal.usage)


def park_or_rotate_on_limit(
    task: Task,
    match: LimitMatch,
    *,
    lane: str,
    now: datetime | None = None,
    signal: LimitSignal = _NO_SIGNAL,
) -> TaskAttempt | None:
    """Reactive limit handler: rotate accounts before parking (multi-account #C1), or park.

    On a subscription session/weekly limit, record the CURRENT account exhausted and
    re-consult the credential selector (routing scope = the task's ticket overlay): if another
    account is still healthy, REQUEUE the task to rotate onto it (no lane park) so the next
    dispatch runs on the fresh account; only when every account is exhausted does the whole
    lane park (auto-resume at the earliest reset). A single unrouted credential, a transient
    rate limit falls through to :func:`park_task_on_limit` unchanged. A metered credit or access refusal under
    the composite or ``api_key`` provider marks the signing key spent and requeues, or parks behind the open
    plan window when no key is left; on a person's own key it fails the run. Work riding a person's own logins
    rotates and parks within that person's pool only. ``None`` (→ caller records a terminal FAILED) when the cause
    has no time-based recovery; a leak block also alerts the owner once, since nothing will ever retry it.
    ``signal.usage`` is the spend the triggering result billed — this handler
    only ever fires POST-turn (a limit was reported ON a result), so it is carried through
    to whichever :class:`TaskAttempt` records the park.
    """
    if match.cause is LimitCause.LEAK_BLOCKED:
        _alert_owner_of_leak_block(task, match)
        return None
    moment = now or timezone.now()
    if match.cause in METERED_KEY_REFUSAL_CAUSES:
        refusal = SignerRefusal(task, lane, signal.account, match.cause, signal.pool)
        if refusal.on_a_persons_key:
            return None
        if (retry_at := refusal.spend(moment=moment, paid=False)) is not None:
            return record_park(
                task, reason=f"{LIMIT_PARKED_PREFIX}{match.as_reason()}", not_before=retry_at, usage=signal.usage
            )
    if lane == TaskAttempt.Lane.SUBSCRIPTION and signal.account:
        moved = _off_the_signing_login(task, match, moment=moment, signal=signal)
        if moved is not None:
            return moved
    reset = effective_resets_at(match.cause, _reported_reset(match, signal), moment)
    if reset is None:
        return None
    rotates = lane == TaskAttempt.Lane.SUBSCRIPTION and match.cause in SUBSCRIPTION_LIMIT_CAUSES
    rotated = _rotate_or_none(task, match, reset=reset, moment=moment, signal=signal) if rotates else None
    return rotated or park_task_on_limit(task, match, lane=lane, now=moment, signal=signal)


def _rotate_or_none(
    task: Task,
    match: LimitMatch,
    *,
    reset: datetime,
    moment: datetime,
    signal: LimitSignal = _NO_SIGNAL,
) -> TaskAttempt | None:
    """Record the exhausted account + reselect: requeue to rotate, park if all spent, else ``None``.

    ``None`` means nothing was routed (no account named and no sticky pick), so the caller
    falls back to the plain lane park. ``signal.account`` is the one this dispatch signed
    with; with none, no account can be told apart from the one that refused, so the task waits
    for the reported reset rather than guessing the signer from the sticky pointer.
    The credential import is call-time so the domain credential factory
    is only pulled in when a subscription limit actually fires. The routing scope is always
    the task's own ticket overlay — derived here rather than pre-computed by the caller, so it
    is not a second parameter naming the same fact.
    """
    from teatree.credential_config import (
        AllTokensExhaustedError,
        ReactiveLimit,
        record_reactive_exhaustion_and_reselect,
    )

    scope = task.ticket.overlay or ""  # the overlay the per-account selector routes for
    owner = signer_owner(task, signal.pool)
    signing = signal.account
    limit = ReactiveLimit(
        resets_at=reset,
        weekly=match.cause is LimitCause.SUBSCRIPTION_WEEKLY,
        pass_path=signal.account or None,
    )
    try:
        healthy = record_reactive_exhaustion_and_reselect(scope=scope, limit=limit, now=moment, owner=owner)
    except AllTokensExhaustedError as exc:
        return park_task_on_all_exhausted(
            task,
            resets_at=exc.earliest_reset or reset,
            lane=TaskAttempt.Lane.SUBSCRIPTION,
            now=moment,
            usage=signal.usage,
        )
    if healthy is None:
        return None
    if healthy == signing or not signing:
        waits = "signing account still selected" if signing else "the signing account is not known"
        reason = f"{LIMIT_PARKED_PREFIX}{match.as_reason()} — {waits}"
        if owner:
            return _park_on_own_logins(task, reason=reason, resets_at=reset, moment=moment, signal=signal)
        return record_park(task, reason=reason, not_before=_future_park_instant(reset, moment), usage=signal.usage)
    logger.info("Task %s rotating off an exhausted subscription account to a healthy one", task.pk)
    return _requeue_for_rotation(task, moment=moment, usage=signal.usage)


def _off_the_signing_login(
    task: Task, match: LimitMatch, *, moment: datetime, signal: LimitSignal
) -> TaskAttempt | None:
    """Requeue at once for another login when the signing one refused, leaving the pool as it is; else ``None``."""
    if match.cause is LimitCause.LOGIN_NOT_ALLOWED:
        if not another_pool_login_serves(task, refused=signal.account, pool=signal.pool):
            return None
        return record_park(
            task, reason=f"{LIMIT_PARKED_PREFIX}{match.as_reason()}", not_before=moment, usage=signal.usage
        )
    if source_health(match.cause) is SourceHealth.INVALID:
        return _set_login_aside(task, match, moment=moment, signal=signal)
    return None


def _set_login_aside(task: Task, match: LimitMatch, *, moment: datetime, signal: LimitSignal) -> TaskAttempt:
    scope, owner = task.ticket.overlay or "", signer_owner(task, signal.pool)
    try:
        set_login_aside_and_reselect(
            scope=scope, account=signal.account, health=source_health(match.cause), now=moment, owner=owner
        )
    except AllTokensExhaustedError as exc:
        return park_task_on_all_exhausted(
            task,
            resets_at=exc.earliest_reset,
            lane=TaskAttempt.Lane.SUBSCRIPTION,
            now=moment,
            usage=signal.usage,
        )
    logger.info("Task %s rotating off a refused subscription login to a healthy one", task.pk)
    return _requeue_for_rotation(task, moment=moment, usage=signal.usage)


def _requeue_for_rotation(task: Task, *, moment: datetime, usage: "AttemptUsage | None" = None) -> TaskAttempt:
    """Return *task* to the queue immediately (PENDING) so the next dispatch rotates accounts.

    Records the same ``limit_parked:`` audit attempt shape :func:`record_park` uses (excluded
    from the repair budget — a rotation is a scheduling event, not a work iteration), then
    parks with ``not_before`` at *moment* so the task is claimable on the next tick.
    """
    reason = f"{LIMIT_PARKED_PREFIX}rotating to a healthy subscription account (an account hit its window)"
    return record_park(task, reason=reason, not_before=moment, usage=usage)


def park_task_on_all_exhausted(
    task: Task,
    *,
    resets_at: datetime | None,
    lane: str,
    now: datetime | None = None,
    usage: "AttemptUsage | None" = None,
) -> TaskAttempt:
    """Park *task* behind an ALL-ACCOUNTS-exhausted lane (multi-account #C2).

    Every configured account is spent, so there is no account to rotate to: park the WHOLE
    lane keyed on *resets_at* (the soonest instant ANY account frees up — see
    ``AnthropicTokenUsage.frees_up_at``) so the existing
    ``usage_window_recovery`` chain auto-resumes the task when the soonest account frees up — a
    quiesce, NOT a human escalation. With no reset known at all (every account held), the task parks
    behind :func:`pool_held_park` and :func:`release_pool_held_parks` returns it once its pool has a free account.
    Work riding a person's own logins parks alone, keyed on that person's pool, and writes nothing for the instance.

    An ALREADY-ELAPSED *resets_at* is clamped to :data:`ELAPSED_RESET_GRACE` ahead rather than
    refused. Parking on a past instant would be dead on arrival — the recovery chain clears it
    on its very next tick — but REFUSING outright is worse than the churn it prevents: the
    caller then records a terminal FAILED whose ``all tokens exhausted`` signature maps to
    :attr:`LimitCause.SUBSCRIPTION_WEEKLY`, so the transient-requeue horizon is SEVEN DAYS. A
    stale reset is normally an outage artefact that clears in minutes, so the grace clamp keeps
    recovery at minutes scale while still keying the window in the FUTURE (no instant
    self-clear).

    ``usage`` is ``None`` at this function's own pre-dispatch caller (a ``CredentialError``
    raised before any turn ran) but carries real spend when reached via the post-turn rotation
    path (:func:`_rotate_or_none`), so it is a caller-supplied parameter, never assumed either way.
    """
    moment = now or timezone.now()
    kind = TokenKind.OAUTH if lane == TaskAttempt.Lane.SUBSCRIPTION else TokenKind.API_KEY
    pool = (usage.pool if usage else None) or AccountPool.for_selection(kind, signer_owner(task, None))
    if pool.personal:
        reason = pool_held_park(TokenKind(pool.kind)) if resets_at is None else _ALL_EXHAUSTED
        return _park_on_own_logins(
            task, reason=reason, resets_at=resets_at, moment=moment, signal=LimitSignal(pool=pool, usage=usage)
        )
    announce_every_login_out(paid_verdict(moment), notify_user, logger)
    if resets_at is None:
        logger.warning("Task %s parked — every %s credential is set aside with no reset", task.pk, lane or "ambient")
        return record_park(task, reason=pool_held_park(kind), not_before=moment + POOL_HELD_BACKSTOP, usage=usage)
    reset = _future_park_instant(resets_at, moment)
    UsageWindowState.record_limit(lane=lane, cause=ALL_ACCOUNTS_EXHAUSTED_CAUSE, resets_at=reset, now=moment)
    _auto_engage_token_outage(reset, lane=lane)
    not_before = _park_instant(task, lane=lane, cause=ALL_ACCOUNTS_EXHAUSTED_CAUSE, reset=reset, moment=moment)
    logger.warning(
        "Task %s parked — all %s accounts exhausted; auto-resume at %s",
        task.pk,
        lane or "ambient",
        not_before.isoformat(),
    )
    return record_park(task, reason=_ALL_EXHAUSTED, not_before=not_before, usage=usage)


def release_pool_held_parks(now: datetime) -> int:
    """Return to the queue every task parked behind a pool that has a usable account again, whatever freed it."""
    fallback, held = SubscriptionFallback(now), {kind: pool_held_park(kind) for kind in TokenKind}
    return fallback.release_held_pools(held)


def release_personal_parks(now: datetime) -> int:
    return SubscriptionFallback(now).release_own_held_pools(
        {kind: _own_logins_park(pool_held_park(kind)) for kind in TokenKind}
    )


def release_paid_order_parks(now: datetime) -> int:
    available = [
        task.pk for task in SubscriptionFallback(now).parked_tasks().select_related("ticket") if paid_route_usable(task)
    ]
    return Task.objects.filter(pk__in=available, status=Task.Status.PENDING, not_before__gt=now).update(not_before=None)


def _auto_engage_token_outage(reset: datetime, *, lane: str) -> None:
    if _another_lane_open(lane):
        logger.info("Lane %r parked while another lane can still dispatch; token-outage not engaged", lane or "ambient")
        return
    try:
        ModeOverride.objects.auto_engage_token_outage(resets_at=reset)
    except Exception:
        logger.warning("token-outage auto-engage failed on park — continuing", exc_info=True)
    announce_paid_order_stuck(reset, notify_user, logger)


def _coordinator_has_open_lane(task: Task, lane: str) -> bool:
    return is_coordinating(task.phase) and _another_lane_open(lane)


def _another_lane_open(lane: str) -> bool:
    try:
        return another_lane_can_dispatch(lane)
    except Exception:
        logger.warning("could not tell whether another lane can dispatch — engaging token-outage", exc_info=True)
        return False


#: A dispatch that keeps resolving onto the spent lane gains nothing from another immediate requeue.
_MAX_CONSECUTIVE_OPEN_LANE_REQUEUES = 2
_OPEN_LANE_REQUEUE = f"{LIMIT_PARKED_PREFIX}open lane requeue"


def _consecutive_parks(task: Task, prefix: str) -> int:
    earlier = task.attempts.effective().exclude(error__startswith=prefix).order_by("-pk").values("pk")[:1]
    return task.attempts.filter(error__startswith=prefix, pk__gt=Coalesce(earlier, 0)).park_observations()


def _alert_owner_of_leak_block(task: Task, match: LimitMatch) -> None:
    """Tell the owner once per task: the task stays FAILED until what leaked into its context is found."""
    text = (
        f"Leak block on {task.display_subject()} (phase `{task.phase}`): {match.phrase}. The request was refused "
        "before the model saw it; the task is FAILED and will not be retried until the content is removed."
    )
    try:
        notify_user(
            text,
            kind=NotifyKind.INFO,
            idempotency_key=f"leak_blocked:{task.pk}",
            audience=NotifyAudience.ADMIN_ESCALATION,
        )
    except Exception:
        logger.warning("owner alert for a leak block failed — continuing", exc_info=True)


def _alert_owner_of_budget_park(window: UsageWindowState, match: LimitMatch, *, reset: datetime) -> None:
    """Tell the owner once per window: only raising the cap or funding the wallet resumes the lane sooner."""
    text = (
        f"Metered lane parked: the provider refused on a spend limit ({match.phrase}). "
        f"Dispatches on lane `{window.lane or 'ambient'}` resume at {reset.astimezone(UTC):%Y-%m-%d %H:%M} UTC; "
        "raise the key's spend cap or fund the wallet to resume sooner."
    )
    try:
        notify_user(
            text,
            kind=NotifyKind.INFO,
            idempotency_key=f"provider_budget_parked:{window.pk}",
            audience=NotifyAudience.ADMIN_ESCALATION,
        )
    except Exception:
        logger.warning("owner alert for a provider-budget park failed — continuing", exc_info=True)


def maybe_park_for_active_window(task: Task, *, lane: str, now: datetime | None = None) -> TaskAttempt | None:
    """Admission guard — park *task* if an uncleared window still covers *lane*, else ``None``.

    ``None`` (dispatch proceeds) when no window covers the lane, or the covering window's
    reset has already passed (recovery will clear it, so let the dispatch try). Otherwise
    the task is parked with ``not_before`` at the window's re-arm instant — the same shape
    :func:`park_task_on_limit` produces — so no attempt is burned on a lane
    that will 429.
    """
    moment = now or timezone.now()
    window = instance_window_over(task, lane, now=moment)
    if window is None or window.resets_at is None:
        return None
    outlived = SubscriptionFallback(moment).retire_if_outlived
    if lane == TaskAttempt.Lane.SUBSCRIPTION and outlived(window, scope=task.ticket.overlay or ""):
        return None
    lane_name = str(lane.value) if isinstance(lane, TaskAttempt.Lane) else (lane or "ambient")
    if _consecutive_parks(
        task, _OPEN_LANE_REQUEUE
    ) < _MAX_CONSECUTIVE_OPEN_LANE_REQUEUES and _coordinator_has_open_lane(task, lane):
        reason = f"{_OPEN_LANE_REQUEUE}: window on lane {lane_name!r} active, another lane can dispatch"
        return record_park(task, reason=reason, not_before=moment)
    reason = f"{LIMIT_PARKED_PREFIX}admission: {window.cause} window on lane {lane_name!r} active"
    return record_park(task, reason=reason, not_before=window.resets_at)


def record_park(
    task: Task,
    *,
    reason: str,
    not_before: datetime,
    usage: "AttemptUsage | None" = None,
    options: ParkOptions = _PROVIDER_PARK,
) -> TaskAttempt:
    with transaction.atomic():
        return _record_locked_park(
            task,
            reason=reason,
            not_before=not_before,
            usage=usage,
            options=options,
            late=locked_run_task(task, allow_unclaimed=True) is None,
        )


def _record_locked_park(  # noqa: PLR0913  # gate-relax[complexity_suppression]: each keyword is one column of the attempt it records.
    task: Task,
    *,
    reason: str,
    not_before: datetime,
    usage: "AttemptUsage | None" = None,
    options: ParkOptions = _PROVIDER_PARK,
    late: bool = False,
) -> TaskAttempt:
    from teatree.agents.attempt_recorder import usage_fields, with_transport_records

    pool = options.pool or (usage.pool if usage is not None else None)
    attempt = TaskAttempt.objects.create(
        task=task,
        ended_at=timezone.now(),
        exit_code=1,
        error=reason,
        late_interruption=late,
        result=with_transport_records({"summary": options.summary} if options.summary else None, usage),
        **usage_fields(usage, task=task, pool=pool),
    )
    if late:
        return attempt
    if usage is not None:
        attest_checkout_on_park()
    if is_coordinating(task.phase) and not_before <= timezone.now():
        # A seat kept through the handoff window would hold the requeue unrun; freed, the park's walk re-seats it now.
        Task.objects.filter(pk=task.pk).update(admitted_at=None)
    task.park(not_before=not_before)
    if is_operator_pause(reason):
        announce_operator_pause(task, reason, attempt_pk=attempt.pk)
    elif OWN_LOGINS_PARK_MARK in reason or (pool is not None and pool.personal):
        return attempt
    elif (
        reason.startswith(LIMIT_PARKED_PREFIX)
        and not signer_owner(task, pool)
        and CredentialIdle.read(timezone.now()) is not None
    ):
        announce_every_login_out(paid_verdict(), notify_user, logger)
    elif options.provider_refused:
        announce_park(reason, not_before=not_before, account=attempt.account or options.account)
    return attempt

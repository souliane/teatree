"""Failure-attempt recording and learned availability for ordered skill routes."""

import contextlib
import logging
import traceback
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from django.db import transaction
from django.utils import timezone

from teatree.agents.credential_owner import another_pool_login_serves, route_credential_owner, signer_owner
from teatree.agents.credential_policy import PAID_LANE_ROUTE
from teatree.agents.harness_dispatch import DispatchHarness
from teatree.agents.harness_registry import HarnessFallbackKind
from teatree.agents.login_outage_alert import announce_every_login_out
from teatree.agents.route_crash_hold import hold_a_route_that_crashed_again
from teatree.agents.runner_failure_taxonomy import UNAUTHENTICATED_STATUS, ProviderFailure, limit_match
from teatree.agents.runner_stream import HarnessOutcome
from teatree.agents.runner_usage import DispatchProvenance, UsageObservation, _attempt_usage
from teatree.agents.skill_routing import QUOTA_AUTH_HOLD, RouteAvailabilityScope, record_route_unavailable
from teatree.config.agent_spawn import AgentRouteCandidate
from teatree.core.modelkit.task_failure_taxonomy import HARNESS_REFUSED_PREFIX, LEASE_LAPSED_PREFIX
from teatree.core.models import Task, TaskAttempt
from teatree.core.models.checkout_exit import attest_checkout_on_park
from teatree.core.models.task_claim_identity import locked_run_task
from teatree.llm.anthropic_limits import (
    LOGIN_NOT_ALLOWED_MARKER,
    SUBSCRIPTION_LIMIT_CAUSES,
    LimitCause,
    believable_refusal_reset,
    refused_key_cause,
    window_horizon,
)
from teatree.paid_gate import paid_verdict
from teatree.utils.secrets import INSTANCE_ACCOUNT_OWNER, AccountPool

if TYPE_CHECKING:
    from teatree.agents.runner import _RouteRetry


@dataclass(frozen=True, slots=True)
class RouteFallback:
    reason: str = ""
    source_attempt_id: int | None = None


NO_ROUTE_FALLBACK = RouteFallback()
_STICKY_KINDS = frozenset({HarnessFallbackKind.AUTH, HarnessFallbackKind.QUOTA, HarnessFallbackKind.QUOTA_EXHAUSTED})


def send_metered_fallback_alert(attempt: TaskAttempt, notify: Callable[..., object], logger: logging.Logger) -> None:
    """Tell the admins, once per outage, that instance work went to a paid lane because every login is out."""
    if attempt.lane == TaskAttempt.Lane.METERED and attempt.account_owner == INSTANCE_ACCOUNT_OWNER:
        announce_every_login_out(paid_verdict(), notify, logger)


@dataclass(frozen=True, slots=True)
class RouteFailureRecord:
    reason: str
    skills: list[str]
    outcome: HarnessOutcome | None = None
    lane: str = ""
    fallback: RouteFallback = NO_ROUTE_FALLBACK
    agent_session_id: str = ""
    kind: HarnessFallbackKind | None = None
    account: str = ""
    refused_before_start: bool = False
    lease_lapsed: bool = False
    pool: AccountPool | None = None

    @property
    def lapsed_lease_refusal(self) -> bool:
        """A 401 on a run whose own lease had ended: no fault of the route or its key, so nothing is held or spent."""
        message = self.outcome.result_message if self.outcome is not None else None
        return self.lease_lapsed and message is not None and message.api_error_status == UNAUTHENTICATED_STATUS

    @property
    def stored_error(self) -> str:
        """The attempt's ``error``: a refusal before the harness opened is stamped so it classifies as one."""
        if self.lapsed_lease_refusal:
            return f"{LEASE_LAPSED_PREFIX}http 401 after the run's lease ended; requeued at once to resume"
        return f"{HARNESS_REFUSED_PREFIX}{self.reason}" if self.refused_before_start else self.reason

    @property
    def refused_login(self) -> str:
        """The signing login when its own account setting refused the run, else empty."""
        return self.account if self.reason.startswith(LOGIN_NOT_ALLOWED_MARKER) else ""

    def another_login_serves(self, task: Task) -> bool:
        """Whether a run its login's own setting refused can start again at once on another login of its pool."""
        return bool(self.refused_login) and another_pool_login_serves(task, refused=self.refused_login, pool=self.pool)

    @property
    def key_refusal(self) -> LimitCause | None:
        return None if self.lapsed_lease_refusal else refused_key_cause(self.reason)

    @property
    def hold(self) -> timedelta | None:
        """How long the failed candidate stays out and its task parked; ``None`` is the short default."""
        if self.kind is not None:
            return QUOTA_AUTH_HOLD if self.kind in _STICKY_KINDS else None
        if self.outcome is None or self.lapsed_lease_refusal:
            return None
        match = limit_match(
            self.outcome.result_message,
            self.outcome.rate_limit_info,
            metered_transport=self.lane == TaskAttempt.Lane.METERED,
            provider_error=self.outcome.provider_error,
        )
        if match is None:
            message = self.outcome.result_message
            return (
                QUOTA_AUTH_HOLD
                if message is not None
                and ProviderFailure.of_status(message.api_error_status) is ProviderFailure.RATE_LIMIT
                else None
            )
        if match.cause is LimitCause.LEAK_BLOCKED:
            return None
        reset = match.stated_reset
        epoch = self.outcome.rate_limit_info.resets_at if self.outcome.rate_limit_info is not None else None
        if epoch is not None:
            with contextlib.suppress(ValueError, OverflowError, OSError):
                reset = datetime.fromtimestamp(epoch, tz=UTC)
        now = timezone.now()
        if (
            reset is not None
            and match.cause in {LimitCause.PROVIDER_ACCESS_DENIED, LimitCause.PROVIDER_BUDGET}
            and believable_refusal_reset(reset.timestamp(), now=now.timestamp()) is None
        ):
            reset = None
        if reset is not None and reset > now and window_horizon(match.cause) is not None:
            return reset - now
        return QUOTA_AUTH_HOLD


def harness_lease_lapsed(harness: object) -> bool:
    lapsed = getattr(harness, "lease_lapsed", None)
    return callable(lapsed) and lapsed() is True


def selected_fallback_reason(fallback: RouteFallback, dispatch: DispatchHarness) -> str:
    reason = fallback.reason
    if not reason and dispatch.route_candidate_index is not None and dispatch.rejected:
        reason = str(dispatch.rejected[-1])
    if dispatch.route_source_skill == PAID_LANE_ROUTE:
        return "; ".join(filter(None, (f"paid: {paid_verdict().reason}", reason)))
    return reason


def dispatch_provider_name(dispatch: DispatchHarness) -> str:
    if dispatch.provider is not None:
        return dispatch.provider.value
    return dispatch.availability_provider


@transaction.atomic
def record_route_failure_attempt(
    task: Task,
    dispatch: DispatchHarness,
    record: RouteFailureRecord,
    *,
    terminal: bool = False,
) -> TaskAttempt:
    from teatree.agents.attempt_recorder import usage_fields

    provenance = DispatchProvenance(
        pool=record.pool,
        reasoning_effort=dispatch.effort or "",
        skills_loaded=tuple(record.skills),
        selected_harness=dispatch.name,
        selected_provider=dispatch_provider_name(dispatch),
        selected_model=dispatch.recorded_model,
        route_candidate_index=dispatch.route_candidate_index,
        route_source_skill=dispatch.route_source_skill,
        fallback_reason=record.fallback.reason,
        fallback_from_attempt_id=record.fallback.source_attempt_id,
    )
    usage = _attempt_usage(
        record.outcome.result_message if record.outcome is not None else None,
        UsageObservation(
            lane=record.lane,
            tool_calls=record.outcome.tool_calls if record.outcome is not None else 0,
            provenance=provenance,
            context_tokens=record.outcome.context_tokens if record.outcome is not None else None,
            model_fell_back=record.outcome is not None and record.outcome.model_fell_back,
        ),
    )
    usage = replace(usage, account=record.account, agent_session_id=record.agent_session_id or usage.agent_session_id)
    late = locked_run_task(task, allow_unclaimed=True) is None
    attempt = TaskAttempt.objects.create(
        task=task,
        ended_at=timezone.now(),
        exit_code=1,
        error=record.stored_error,
        late_interruption=late,
        **usage_fields(usage, task=task),
    )
    if terminal and not late:
        task.fail(reason=record.stored_error, by_holder=True)
    return attempt


def fail_routed_crash(route_retry: "_RouteRetry", skills: list[str], *, reason: str = "") -> TaskAttempt:
    """Record the exception being handled as one FAILED attempt on its route candidate, so the sweep can move on."""
    task, dispatch = route_retry.task, route_retry.dispatch
    error = reason or traceback.format_exc()
    record = RouteFailureRecord(error, skills, account=route_retry.account, pool=route_retry.pool)
    attempt = record_route_failure_attempt(task, dispatch, record, terminal=True)
    scope = RouteAvailabilityScope(task.ticket.overlay or "", route_retry.phase, signer_owner(task, route_retry.pool))
    hold_a_route_that_crashed_again(task, dispatch, attempt, scope)
    return attempt


def learn_route_failure(task: Task, dispatch: DispatchHarness, record: RouteFailureRecord, *, phase: str) -> None:
    hold = record.hold
    owner = route_credential_owner(task, record.pool) if hold is not None else ""
    record_route_unavailable(
        RouteAvailabilityScope(task.ticket.overlay or "", phase, owner),
        AgentRouteCandidate(
            dispatch.name,
            dispatch.model or "",
            dispatch.availability_provider or None,
        ),
        record.reason,
        retry_after=hold,
    )


def park_after_route_failure(task: Task, dispatch: DispatchHarness, record: RouteFailureRecord, *, phase: str) -> None:
    """Park *task* behind a failure that already ran side effects; a quota or auth one holds the candidate too.

    On the paid order a later lane takes over at once: the failed one is held and the task is not made to wait.
    """
    moves_on = (
        dispatch.route_source_skill == PAID_LANE_ROUTE
        and dispatch.has_later_candidate
        and not record.lapsed_lease_refusal
    )
    if moves_on or record.hold is not None:
        learn_route_failure(task, dispatch, record, phase=phase)
    park_until(task, timezone.now() + (timedelta() if moves_on else record.hold or timedelta()))


@transaction.atomic
def park_until(task: Task, not_before: datetime) -> None:
    if locked_run_task(task, allow_unclaimed=True) is not None:
        attest_checkout_on_park()
        task.park(not_before=not_before)


def fallback_reason_for_outcome(
    outcome: HarnessOutcome, *, task: Task, metered_transport: bool, lane: str = "", pool: AccountPool | None = None
) -> str | None:
    """Why the next route candidate should run, or ``None`` when the limit handler decides the outcome.

    Every limit on a person's own credential is theirs to settle, so it never holds a candidate of the overlay.
    """
    if outcome.driver_ended:
        return None
    personal = bool(signer_owner(task, pool))
    matched = limit_match(
        outcome.result_message,
        outcome.rate_limit_info,
        metered_transport=metered_transport,
        personal=personal,
        provider_error=outcome.provider_error,
    )
    if matched is not None:
        if (
            matched.cause is LimitCause.LEAK_BLOCKED
            or (lane == TaskAttempt.Lane.SUBSCRIPTION and matched.cause in SUBSCRIPTION_LIMIT_CAUSES)
            or personal
        ):
            return None
        return matched.as_reason()
    message = outcome.result_message
    if message is not None and message.is_error and ProviderFailure.of_status(message.api_error_status).transient:
        return f"api_error_status={message.api_error_status}"
    return None

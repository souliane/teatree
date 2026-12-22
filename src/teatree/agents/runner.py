"""Headless task runner with checkout custody and harness dispatch."""

import asyncio
import logging
import shutil
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import replace
from functools import partial
from pathlib import Path

from claude_agent_sdk import ClaudeAgentOptions
from django.db import DatabaseError

from teatree.agents._runner_env import DispatchCredential, _provider_child_env, agent_spawn_env
from teatree.agents._runner_options import _build_options, _turn_ceiling  # noqa: F401 — compatibility re-exports
from teatree.agents.checkout_first import missing_checkout_reason
from teatree.agents.credential_owner import credential_owner
from teatree.agents.dispatch_refusal import pre_harness_refusal
from teatree.agents.harness import Harness
from teatree.agents.harness_dispatch import DispatchHarness, later_candidate_usable, resolve_dispatch_harness
from teatree.agents.harness_registry import HarnessFallbackError
from teatree.agents.interrupted_work import hand_over_checkout_work, keep_interrupted_work, newest_attempt_pk
from teatree.agents.live_idle import idle_policy_for
from teatree.agents.open_mr_checkout import open_mr_checkout_refusal, parks_for_push
from teatree.agents.own_pr_review_head import prepare_own_pr_review_head
from teatree.agents.phase_handoff import delivered_phase_handoff
from teatree.agents.pydantic_ai_resume import (
    UnreadableConversationCheckpointError,
    release_finished_thread,
    retain_run_thread,
)
from teatree.agents.result_reuse import reusable_attempt
from teatree.agents.resume_directions import snapshot_task_directions
from teatree.agents.review_task_checkout import provisioned_review_checkout
from teatree.agents.runner_cancel import settle_cancelled_checkout
from teatree.agents.runner_failure_taxonomy import is_missing_conversation, missing_conversation_reason
from teatree.agents.runner_failure_taxonomy import limit_match as _limit_match  # noqa: F401 — compatibility re-export
from teatree.agents.runner_heartbeat import HEARTBEAT_INTERVAL_SECONDS as _HEARTBEAT_INTERVAL
from teatree.agents.runner_heartbeat import (
    HeartbeatRuntime,
    drain_reason_closing_connection,
    drive_with_heartbeat,
    renew_lease_closing_connection,
)
from teatree.agents.runner_interruption import CeilingSalvage, _record_failure
from teatree.agents.runner_outcomes import UNROUTED as _UNROUTED  # noqa: F401 — compatibility re-export
from teatree.agents.runner_outcomes import Transport as _Transport
from teatree.agents.runner_outcomes import lost_a_seat, record_skill_assurance_attempt
from teatree.agents.runner_outcomes import outcome_failure as _outcome_failure  # noqa: F401 — compatibility re-export
from teatree.agents.runner_outcomes import record_outcome as _record_outcome
from teatree.agents.runner_outcomes import record_success as _record_success  # noqa: F401 — compatibility re-export
from teatree.agents.runner_outcomes import resolve_dispatch_lane as _resolve_dispatch_lane
from teatree.agents.runner_preparation import Preflight as _Preflight
from teatree.agents.runner_preparation import PreparedRun as _PreparedRun
from teatree.agents.runner_preparation import RunPaths as _RunPaths
from teatree.agents.runner_preparation import (
    _admission_park_or_child_env,
    _ChildEnvDispatch,
    _park_or_refuse_credential_gap,
    _resolve_child_env_or_failure,
    load_resume_thread,
    resolve_backend_or_failure,
)
from teatree.agents.runner_preparation import prepare_run as _prepare_run
from teatree.agents.runner_resume import drive_with_resume_recovery, guarded_run
from teatree.agents.runner_route_exception import _retry_route_exception, refused_before_open
from teatree.agents.runner_route_recording import NO_ROUTE_FALLBACK as _NO_ROUTE_FALLBACK
from teatree.agents.runner_route_recording import RouteFailureRecord as _RouteFailureRecord
from teatree.agents.runner_route_recording import RouteFallback as _RouteFallback
from teatree.agents.runner_route_recording import dispatch_provider_name as _dispatch_provider_name
from teatree.agents.runner_route_recording import fail_routed_crash as _fail_routed_crash
from teatree.agents.runner_route_recording import fallback_reason_for_outcome as _fallback_reason_for_outcome
from teatree.agents.runner_route_recording import harness_lease_lapsed as _harness_lease_lapsed
from teatree.agents.runner_route_recording import selected_fallback_reason as _selected_fallback_reason
from teatree.agents.runner_route_recording import send_metered_fallback_alert
from teatree.agents.runner_route_retry import RouteRetry as _RouteRetry
from teatree.agents.runner_skill_staging import park_if_worker_skill_roots_empty, staged_skills_or_refusal
from teatree.agents.runner_stream import HarnessOutcome, _collect  # noqa: F401 — compatibility re-export
from teatree.agents.runner_usage import DispatchProvenance
from teatree.agents.runner_watchdog import WATCHDOG_MAX_RUNTIME_SECONDS, LoopWatchdog
from teatree.agents.skill_assurance import SkillDispatchError
from teatree.agents.spawn_payload import AgentSpawnError
from teatree.core import overlay_loader
from teatree.core.cleanup.process_table import nested_pid_namespace
from teatree.core.coordinator_turn import is_resident_coordinator
from teatree.core.modelkit.db_retry import wait_out_locked_writes
from teatree.core.models import LeaseLostError, SeatLostError, Task, TaskAttempt
from teatree.core.models.task_claim import drive_claim
from teatree.core.notify import notify_user
from teatree.core.worktree.checkout_fence import (
    CheckoutFenceError,
    park_refused_checkout,
    park_task_checkout,
    verify_task_checkout,
)
from teatree.core.worktree.occupancy import WorktreeOccupiedError, occupy_ticket_checkout, task_holder_id
from teatree.deploy_roles import agent_run_refusal
from teatree.llm.credentials import CredentialError
from teatree.types import SkillMetadata
from teatree.utils.run import TimeoutExpired
from teatree.utils.secrets import AccountSourceError

logger = logging.getLogger(__name__)

__all__ = [
    "HarnessOutcome",
    "LoopWatchdog",
    "_provider_child_env",
    "_resolve_backend_or_failure",
    "_resolve_child_env_or_failure",
    "run_agent",
    "shutil",
]

# Lease duration the heartbeat renews to. The renewal runs as an asyncio task on
# the SAME event loop the headless agent drives, so under CPU/event-loop
# starvation (a loaded box running several coders at once) the ``sleep`` between
# renewals stretches far past its nominal 60s. With the DB default 300s lease that
# is only ~5 heartbeats of slack: a starved worker misses a few renewals, its OWN
# ``reclaim_orphaned_claims`` scanner sees the lease expired and re-queues the task,
# and the still-running coder then aborts with "lease lost: re-claimed by another
# worker" — a self-inflicted reclaim, NOT a second executor. Renewing to 15x the
# heartbeat interval widens the slack to ~15 min of continuous starvation before a
# false lapse, while a genuinely dead session's task still reclaims after the wider window.
_LEASE_SECONDS = 15 * _HEARTBEAT_INTERVAL  # 900s


def _or_route_retry[T](
    step: Callable[[], T],
    preflight: "_Preflight",
    route_retry: _RouteRetry,
    route_fallback: _RouteFallback,
) -> T | TaskAttempt:
    """Run a step before the harness opens; a typed fallback moves to the next route candidate."""
    task = route_retry.task
    try:
        return step()
    except HarnessFallbackError as exc:
        retry = _retry_route_exception(
            refused_before_open(exc),
            task=task,
            preflight=preflight,
            route_retry=route_retry,
            route_fallback=route_fallback,
        )
        if retry is not None:
            return retry
        logger.warning("Refusing dispatch for task %s: %s", task.pk, exc)
        return _record_failure(task, error=str(exc))  # no-usage: refused before any turn was billed


def _ready_run_or_failure(
    preflight: "_Preflight",
    route_retry: _RouteRetry,
    route_fallback: _RouteFallback,
    lane: str,
) -> tuple[DispatchCredential, _PreparedRun] | TaskAttempt:
    dispatch = preflight.dispatch
    index = dispatch.route_candidate_index
    child_env = _ChildEnvDispatch(lane, route_retry.phase, index is not None)
    if index is not None and dispatch.has_later_candidate:
        later = partial(
            later_candidate_usable,
            route_retry.task,
            phase=route_retry.phase or None,
            skills=preflight.skills,
            held_pools=dispatch.held_pools | {index},
        )
        child_env = replace(child_env, later_candidate=later)
    credential = _or_route_retry(
        lambda: _admission_park_or_child_env(route_retry.task, dispatch.harness, dispatch.provider, context=child_env),
        preflight,
        route_retry,
        route_fallback,
    )
    if isinstance(credential, TaskAttempt):
        return credential
    try:
        prepared = _or_route_retry(
            lambda: _prepare_run(
                route_retry.task,
                preflight,
                phase=route_retry.phase,
                handoff=route_retry.paths.handoff,
                credential=credential,
            ),
            preflight,
            route_retry,
            route_fallback,
        )
    except SkillDispatchError as exc:
        logger.warning("Refusing task %s: %s", route_retry.task.pk, exc)
        attempt = park_if_worker_skill_roots_empty(route_retry.task, exc)
        if attempt is None:
            attempt = _record_failure(  # no-usage: required skill refused before the harness opened; no turn billed
                route_retry.task, error=str(exc), result={"skill_assurance": exc.assurance}
            )
        record_skill_assurance_attempt(route_retry.task, attempt)
        return attempt
    if isinstance(prepared, TaskAttempt):
        return prepared
    return credential, prepared


@wait_out_locked_writes()
def run_agent(
    task: Task,
    *,
    phase: str,
    overlay_skill_metadata: SkillMetadata,
) -> TaskAttempt:
    """Hold checkout occupancy before driving the task claim and harness."""
    if refusal := agent_run_refusal():
        return _refused_or_parked(task, refusal)
    if missing := missing_checkout_reason(task):
        return park_task_checkout(task, reason=missing)
    namespace = nested_pid_namespace()
    try:
        with occupy_ticket_checkout(
            task.ticket, holder=task_holder_id(task), holder_session=task.claimed_by_session, namespace=namespace
        ) as path:
            verify_task_checkout(task, path)
            before_run = newest_attempt_pk(task)
            attempt = None
            with (
                drive_claim(task),
                delivered_phase_handoff(task, attempt_of_run=lambda: attempt) as handoff,
            ):
                try:
                    attempt = _run_agent(
                        task,
                        phase=phase,
                        overlay_skill_metadata=overlay_skill_metadata,
                        paths=_RunPaths(handoff),
                    )
                    _alert_owner_of_metered_fallback(attempt)
                    return attempt
                finally:
                    if path:
                        settle_cancelled_checkout(task, Path(path))
                        keep_interrupted_work(task, after_attempt=before_run)
    except (WorktreeOccupiedError, CheckoutFenceError) as exc:
        logger.warning("Parking dispatch for task %s: %s", task.pk, exc)
        return park_refused_checkout(task, exc)


def _alert_owner_of_metered_fallback(attempt: TaskAttempt) -> None:
    send_metered_fallback_alert(attempt, notify_user, logger)


def _run_agent(
    task: Task,
    *,
    phase: str,
    overlay_skill_metadata: SkillMetadata,
    paths: _RunPaths | None = None,
    route_fallback: _RouteFallback = _NO_ROUTE_FALLBACK,
) -> TaskAttempt:
    """Drive an agent for *task* in-process via the ``agent_harness`` backend."""
    paths = paths or _RunPaths()
    preflight = _preflight(task, phase=phase, overlay_skill_metadata=overlay_skill_metadata)
    if isinstance(preflight, TaskAttempt):
        return preflight
    harness = preflight.dispatch.harness

    def again(fallback: _RouteFallback, run_paths: _RunPaths) -> TaskAttempt:
        return _run_agent(
            task, phase=phase, overlay_skill_metadata=overlay_skill_metadata, paths=run_paths, route_fallback=fallback
        )

    route_retry = _RouteRetry(task, phase, paths, preflight.dispatch, again, _alert_owner_of_metered_fallback)

    # Read off the SAME selection that built the harness, so a probe answering differently on
    # a second pass can never split the transport from its credential.
    lane = _resolve_dispatch_lane(harness, preflight.dispatch.provider)

    ready = _ready_run_or_failure(preflight, route_retry, route_fallback, lane)
    if isinstance(ready, TaskAttempt):
        return ready
    if paths.review_cwd:
        return _run_ready_agent(ready, preflight, route_retry, route_fallback, lane)
    with ExitStack() as stack:
        try:
            review_cwd = stack.enter_context(provisioned_review_checkout(task, phase=phase))
        except (OSError, RuntimeError, ValueError, TimeoutExpired, DatabaseError) as exc:
            error = f"review checkout provisioning failed: {exc}"
            return _record_failure(task, error=error)  # no-usage: provisioning failed before the harness opened
        return _run_ready_agent(
            ready, preflight, replace(route_retry, paths=replace(paths, review_cwd=review_cwd)), route_fallback, lane
        )


_LOST_BEFORE_A_TURN = (LeaseLostError, UnreadableConversationCheckpointError)
_UNSTARTED = (*_LOST_BEFORE_A_TURN, AccountSourceError, CredentialError, AgentSpawnError, HarnessFallbackError)


def _never_started(
    exc: Exception, preflight: _Preflight, route_retry: _RouteRetry, route_fallback: _RouteFallback, lane: str
) -> TaskAttempt:
    """The attempt of a run no turn was billed for, with the one-line cause the repair-halt reads, not SDK frames."""
    task = route_retry.task
    if isinstance(exc, _LOST_BEFORE_A_TURN):
        return _record_failure(task, error=str(exc))  # no-usage: lost before a turn; a mid-turn loss returns its usage
    if isinstance(exc, AccountSourceError):
        return _park_or_refuse_credential_gap(task, exc, _ChildEnvDispatch(lane=lane))
    attempt = _retry_route_exception(
        exc, task=task, preflight=preflight, route_retry=route_retry, route_fallback=route_fallback
    )
    if attempt is None:
        logger.warning("Refusing dispatch for task %s: %s", task.pk, exc)
        attempt = _record_failure(task, error=str(exc))  # no-usage: the harness never opened, so no turn was billed
    return attempt


def _crashed(exc: Exception, preflight: _Preflight, route_retry: _RouteRetry, *, resume: str | None) -> TaskAttempt:
    """The attempt of a run that broke; a lost seat, and a crash no route covers, are raised on."""
    if lost_a_seat(exc):
        raise SeatLostError(str(exc)) from exc
    missing = missing_conversation_reason(resume) if resume and is_missing_conversation(exc) else ""
    if preflight.dispatch.route_candidate_index is not None:
        return _fail_routed_crash(route_retry, preflight.skills, reason=missing)
    if not missing:
        raise exc
    return _record_failure(route_retry.task, error=missing)  # no-usage: the CLI refused the resume before any turn


def _run_ready_agent(
    ready: tuple[DispatchCredential, _PreparedRun],
    preflight: _Preflight,
    route_retry: _RouteRetry,
    route_fallback: _RouteFallback,
    lane: str,
) -> TaskAttempt:
    task = route_retry.task
    phase = route_retry.phase
    review_cwd = route_retry.paths.review_cwd
    harness = preflight.dispatch.harness
    credential, prepared = ready
    route_retry = replace(route_retry, account=credential.account, pool=credential.pool)
    if review_cwd:
        prepared = prepared.with_review_checkout(review_cwd)

    def drive(run: _PreparedRun) -> HarnessOutcome:
        nonlocal prepared
        prepared = run
        return asyncio.run(
            _drive_with_heartbeat(
                task,
                run.prompt,
                run.options,
                guarded_run(task, run, preflight.dispatch, phase=phase),
                watchdog=LoopWatchdog(max_runtime_seconds=WATCHDOG_MAX_RUNTIME_SECONDS),
                directions=preflight.directions,
            )
        )

    try:
        with agent_spawn_env():
            resumed = load_resume_thread(harness)
            outcome = drive_with_resume_recovery(task, prepared, harness=preflight.dispatch.name, drive=drive)
    except _UNSTARTED as exc:
        return _never_started(exc, preflight, route_retry, route_fallback, lane)
    except Exception as exc:  # noqa: BLE001 — _crashed raises on what no route covers
        return _crashed(exc, preflight, route_retry, resume=prepared.options.resume)

    if not outcome.lease_lost:
        retain_run_thread(task, outcome.thread, replaces=resumed)
    route_failure = _fallback_reason_for_outcome(
        outcome,
        pool=credential.pool,
        task=task,
        metered_transport=harness.capabilities.metered_lane,
        lane=lane,
    )
    if preflight.dispatch.route_candidate_index is not None and route_failure:
        return route_retry.after(
            _RouteFailureRecord(
                route_failure,
                preflight.skills,
                outcome,
                lane,
                _RouteFallback(
                    _selected_fallback_reason(route_fallback, preflight.dispatch),
                    route_fallback.source_attempt_id,
                ),
                account=credential.account,
                pool=credential.pool,
                lease_lapsed=_harness_lease_lapsed(harness),
            ),
        )
    attempt = _record_outcome(
        task,
        replace(
            outcome,
            compaction_stopped=prepared.compaction_guard.stopped_run,
            resumed=bool(prepared.options.resume),
        ),
        harness,
        CeilingSalvage(
            phase=phase,
            lane=lane,
            account=credential.account,
            provenance=DispatchProvenance(
                pool=credential.pool,
                reasoning_effort=prepared.options.effort or "",
                skills_loaded=tuple(preflight.skills),
                skill_assurance=prepared.skill_assurance,
                selected_harness=preflight.dispatch.name,
                selected_provider=_dispatch_provider_name(preflight.dispatch),
                selected_model=preflight.dispatch.recorded_model or prepared.options.model or "",
                route_candidate_index=preflight.dispatch.route_candidate_index,
                route_source_skill=preflight.dispatch.route_source_skill,
                fallback_reason=_selected_fallback_reason(route_fallback, preflight.dispatch),
                fallback_from_attempt_id=route_fallback.source_attempt_id,
            ),
        ),
        transport=_Transport(account=credential.account, metered=harness.capabilities.metered_lane),
    )
    release_finished_thread(task, attempt)
    return attempt


def _refused_or_parked(task: Task, refusal: str) -> TaskAttempt:
    """Fail the task on *refusal*, except unpublished commits: their push is queued and the task waits for it."""
    if parks_for_push(refusal) and hand_over_checkout_work(task):
        return park_task_checkout(task, reason=refusal)
    logger.warning("Refusing dispatch for task %s: %s", task.pk, refusal)
    return _record_failure(task, error=refusal)  # no-usage: refused before the harness opened — no turn billed


def _preflight(
    task: Task,
    *,
    phase: str,
    overlay_skill_metadata: SkillMetadata,
) -> _Preflight | TaskAttempt:
    """The refusals that must all pass before a turn can be billed, as one short-circuit."""
    hooks = (overlay.hold_or_arm_review for overlay in overlay_loader.get_all_overlays().values())
    hold_or_arm_review = next((hook for hook in hooks if hook is not None), None)

    if hold_or_arm_review is not None and (held := hold_or_arm_review(task, phase=phase)) is not None:
        return held
    if (held := prepare_own_pr_review_head(task, phase=phase) or reusable_attempt(task, phase=phase)) is not None:
        return held
    if credential_owner(task).settle_on(task):
        refusal = pre_harness_refusal(task, phase=phase) or open_mr_checkout_refusal(task, phase=phase)
    else:
        refusal = f"lease lost for task {task.pk}: the credential pool was not bound"
    if refusal is not None:
        return _refused_or_parked(task, refusal)

    staged = staged_skills_or_refusal(task, phase=phase, overlay_skill_metadata=overlay_skill_metadata)
    if isinstance(staged, TaskAttempt):
        return staged
    stage_skills, skills = staged
    directions = snapshot_task_directions(task)
    if isinstance(directions, TaskAttempt):
        return directions
    dispatch = _resolve_backend_or_failure(task, phase=phase, skills=skills)
    return (
        dispatch
        if isinstance(dispatch, TaskAttempt)
        else _Preflight(stage_skills=stage_skills, dispatch=dispatch, skills=skills, directions=directions)
    )


def _resolve_backend_or_failure(
    task: Task, *, phase: str = "", skills: list[str] | None = None
) -> DispatchHarness | TaskAttempt:
    return resolve_backend_or_failure(task, partial(resolve_dispatch_harness, task, phase=phase or None, skills=skills))


_renew_lease_closing_connection = partial(renew_lease_closing_connection, lease_seconds=_LEASE_SECONDS)


async def _drive_with_heartbeat(  # noqa: PLR0913  # gate-relax[complexity_suppression]: the five things a drive runs on, and the directions it keeps.
    task: Task,
    prompt: str,
    options: ClaudeAgentOptions,
    harness: Harness,
    *,
    watchdog: LoopWatchdog,
    directions: tuple[str, ...] | None = None,
) -> HarnessOutcome:
    return await drive_with_heartbeat(
        task,
        prompt,
        options,
        harness,
        runtime=HeartbeatRuntime(
            watchdog=watchdog,
            heartbeat_interval=_HEARTBEAT_INTERVAL,
            renew_lease=_renew_lease_closing_connection,
            drain_reason=drain_reason_closing_connection,
            idle_policy=idle_policy_for(task.phase, resident=is_resident_coordinator(task)),
            directions=directions,
        ),
    )

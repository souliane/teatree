"""The dormant-artifact sweep — the loss-free reclaim, off the destructive ladder.

It is also the factory's unattended housekeeping caller: each pass drains the
terminal-ticket teardown backlog and releases orphan per-worktree env dirs, both of
which would otherwise wait for an operator to type ``clean-all``.

Its own module because it is its own pass. It has its own scanner
(:class:`~teatree.loop.scanners.artifact_eviction.ArtifactEvictionScanner`), its own
cadence, its own marker fields, and — the reason that matters — its own authority:
nothing it removes is destructive at any fullness, so it is not gated on the disk-CRIT
band.

What it removes and what protects it is :mod:`teatree.core.cleanup.artifact_eviction`;
this module is the loop-facing wrapper that plans, records, executes and re-records.
"""

import logging
import os
import time
from collections.abc import Callable
from datetime import UTC
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

from django.utils import timezone

from teatree.config import clone_root, worktree_root
from teatree.core.cleanup.artifact_eviction import (
    ArtifactEvictionPlan,
    EvictionOutcome,
    evict_artifacts,
    plan_artifact_eviction,
)
from teatree.core.cleanup.isolated_roots import (
    kept_reason_counts,
    reap_idle_isolated_databases,
    reap_orphan_isolated_worktree_roots,
)
from teatree.core.cleanup.orphan_worktrees import reap_orphan_raw_worktrees
from teatree.core.cleanup.process_table import read_process_table, report_blind_once
from teatree.core.cleanup.reclaim_pressure import (
    ARTIFACT_IDLE_DAYS,
    DISK_CRIT_FREE_GB,
    below_floor,
    effective_disk_floor_gb,
)
from teatree.core.cleanup.redundant_refs import RefSweep, delete_landed_branches, release_redundant_resume_refs
from teatree.core.cleanup.stale_items import StaleKind, record_left
from teatree.core.factory.report import ReportKind, clear, report
from teatree.core.modelkit.notify_policy import NotifyAudience
from teatree.core.notify import notify_user_outcome
from teatree.core.notify_types import NotifyKind, NotifyReason
from teatree.core.retention.run_scratch_sweep import sweep_run_scratch
from teatree.core.retention.scratch import sweep_scratch
from teatree.core.retention.workspace_scratch import sweep_workspace_scratch
from teatree.deploy_roles import ROLE_SETTING
from teatree.loop import disk_consumers
from teatree.loop.dispatch import ActionPayload
from teatree.loop.mechanical_plan import GIB, FreePlan, append_stopped_deletions, persist_plan, sampled
from teatree.loop.reclaim_yield import payload_inodes, pressure_idle_days
from teatree.loop.scanners.resource_pressure import measure_resources
from teatree.loop.teardown_drain import drain_teardown_backlog, under_disk_target
from teatree.loop.tick_budget import pass_budget_seconds
from teatree.loop.transcript_reclaim_step import reclaim_old_transcripts
from teatree.loops.dream.transcript_sweep import SWEEP_BUDGET_SECONDS
from teatree.utils.disposable_checkout import disposable_roots
from teatree.utils.git_containment.mirror import IDLE_SECONDS as MIRROR_IDLE_SECONDS
from teatree.utils.git_containment.mirror import MirrorRefusalError, MirrorRoot

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from teatree.core.models.resource_pressure_marker import ResourcePressureMarker

#: The whole pass — walk, sizing, re-walks, deletions — ends inside this, well under the
#: resource_pressure tick's 300 s deadline, so it finishes as a recorded partial run.
ARTIFACT_PASS_BUDGET_SECONDS = 120.0
#: The orphan env-dir reaper's checkout walk; together with the pass above, inside the 300 s tick.
ENV_DIR_WALK_BUDGET_SECONDS = 60.0
#: Not delivered because the notify policy decided so — recorded for the pulled surface, which a retry cannot change.
_WITHHELD_BY_DESIGN = frozenset({NotifyReason.ROUTED_TO_PULL, NotifyReason.INTERNAL_AUDIENCE})


def sweep_artifacts(payload: ActionPayload) -> None:
    """Reclaim dormant build artifacts — the loss-free pass, off the destructive ladder."""
    from teatree.core.models.resource_pressure_marker import ResourcePressureMarker

    marker = ResourcePressureMarker.load()
    observed_free = payload.get("free_gb", marker.last_disk_free_gb)
    before = measure_resources() if observed_free is not None else None
    free_before = before.disk_free_gb if before is not None and not before.disk_probe_degraded else None
    ceiling = ARTIFACT_PASS_BUDGET_SECONDS + ENV_DIR_WALK_BUDGET_SECONDS
    budget = pass_budget_seconds(payload.get("budget_seconds"), ceiling=ceiling)
    deadline = time.monotonic() + budget
    # Stamped first: a pass the tick deadline kills must still consume its cadence.
    # NEVER last_freed_at: that field gates the DESTRUCTIVE ladder's anti-thrash
    # rate-limit, and a throttled CRITICAL band silently degrades to a WARN.
    marker.last_artifact_sweep_at = timezone.now()
    marker.save(update_fields=["last_artifact_sweep_at"])
    plan = FreePlan(resource="artifacts")
    eviction = _surveyed_artifacts(payload, budget_seconds=min(ARTIFACT_PASS_BUDGET_SECONDS, budget * 2 / 3))
    _append_artifact_steps(plan, eviction)
    persist_plan(marker, plan, field_name="last_artifact_plan", caller="sweep_artifacts")
    # A refused survey has already said why in `plan.steps`; running the deletion half over
    # its empty candidate list re-reads the process table only to report the same refusal twice.
    outcome = EvictionOutcome() if eviction.refusal else evict_artifacts(eviction)
    plan.reclaimed_gb += outcome.freed_bytes / GIB
    plan.lane_refusals["artifact eviction"] = eviction.refusal or outcome.refusal
    append_stopped_deletions(plan, "artifact eviction", outcome.refusal, outcome.skipped)
    persist_plan(marker, plan, field_name="last_artifact_plan", caller="sweep_artifacts")
    if time.monotonic() < deadline:
        _release_idle_database_copies(plan, deadline=min(deadline, time.monotonic() + 30))
        persist_plan(marker, plan, field_name="last_artifact_plan", caller="sweep_artifacts")
    else:
        plan.steps.append("DEFER idle database copies — pass budget exhausted")
    if time.monotonic() < deadline:
        _sweep_worker_scratch(plan, marker=marker, deadline=deadline)
        persist_plan(marker, plan, field_name="last_artifact_plan", caller="sweep_artifacts")
    else:
        plan.steps.append("DEFER worker scratch — pass budget exhausted")
    if time.monotonic() < deadline:
        drain_teardown_backlog(plan, under_disk_pressure=under_disk_target(payload))
        persist_plan(marker, plan, field_name="last_artifact_plan", caller="sweep_artifacts")
    else:
        plan.steps.append("DEFER terminal-ticket teardown drain — pass budget exhausted")
    if time.monotonic() < deadline:
        _release_orphan_env_dirs(plan, deadline=min(deadline, time.monotonic() + ENV_DIR_WALK_BUDGET_SECONDS))
    else:
        plan.steps.append("DEFER orphan env dirs — pass budget exhausted")
    persist_plan(marker, plan, field_name="last_artifact_plan", caller="sweep_artifacts")
    if time.monotonic() < deadline:
        _reap_idle_unregistered_checkouts(plan, deadline=deadline)
        persist_plan(marker, plan, field_name="last_artifact_plan", caller="sweep_artifacts")
    _release_redundant_refs(plan, marker=marker, deadline=deadline)
    _sweep_shipping_copies(plan, deadline=deadline)
    persist_plan(marker, plan, field_name="last_artifact_plan", caller="sweep_artifacts")
    _report_a_pass_that_refused_everything(plan)
    if observed_free is not None:
        _record_reclaim_status(marker, plan, free_before=free_before, payload=payload)
    logger.info("sweep_artifacts reclaimed ~%.2f GB", plan.reclaimed_gb)


def _report_a_pass_that_refused_everything(plan: FreePlan) -> None:
    if reason := plan.refused_everything_reason():
        summary = f"{plan.resource} pass: nothing freed, all steps refused ({reason})"
        report(ReportKind.RECLAIM_ALL_REFUSED, subject=plan.resource, summary=summary)
    else:
        clear(ReportKind.RECLAIM_ALL_REFUSED, subject=plan.resource)


def _record_reclaim_status(
    marker: "ResourcePressureMarker", plan: FreePlan, *, free_before: float | None, payload: ActionPayload
) -> None:
    reading = measure_resources()
    free_after = reading.disk_free_gb
    if free_after is None or reading.disk_probe_degraded:
        plan.steps.append("NEEDS OWNER: free disk could not be measured after reclaim")
        persist_plan(marker, plan, field_name="last_artifact_plan", caller="sweep_artifacts")
        return
    marker.last_reclaimed_gb = max(free_after - free_before, 0.0) if free_before is not None else plan.reclaimed_gb
    floor = effective_disk_floor_gb(DISK_CRIT_FREE_GB)
    inodes = {**payload_inodes(payload), "inodes_free_percent": reading.disk_inodes_free_percent}
    if not below_floor(free_gb=free_after, crit_gb=floor, **inodes):
        marker.reclaim_blocked_since = None
        marker.save(update_fields=["last_reclaimed_gb", "reclaim_blocked_since"])
        return
    marker.reclaim_blocked_since = marker.reclaim_blocked_since or timezone.now()
    marker.save(update_fields=["last_reclaimed_gb", "reclaim_blocked_since"])
    _tell_owner_once_a_day(
        marker, free_gb=free_after, floor_gb=floor, inodes_free_percent=reading.disk_inodes_free_percent
    )


def _tell_owner_once_a_day(
    marker: "ResourcePressureMarker", *, free_gb: float, floor_gb: float, inodes_free_percent: float | None
) -> None:
    """One notice per blocked episode and at most one per UTC day however often the box crosses the floor."""
    episode = marker.reclaim_blocked_since
    if episode is None or marker.claim_reclaim_notice_attempt() is None:
        return
    shortage = (
        f"{free_gb:.1f} GB free and {inodes_free_percent:.1f}% of its inodes free"
        if inodes_free_percent is not None
        else f"{free_gb:.1f} GB free"
    )
    message = (
        f"Disk space is low: {shortage}, and a build needs {floor_gb:.1f} GB. "
        f"The latest automatic cleanup reclaimed {marker.last_reclaimed_gb:.1f} GB, which was not enough. "
        f"Largest consumers: {disk_consumers.summary()}."
    )
    outcome = notify_user_outcome(
        message,
        kind=NotifyKind.INFO,
        idempotency_key=f"resource-reclaim-blocked:{episode.astimezone(UTC).isoformat()}",
        audience=NotifyAudience.ADMIN_ESCALATION,
    )
    if outcome.sent or outcome.reason in _WITHHELD_BY_DESIGN:
        marker.settle_reclaim_notice()


def _release_idle_database_copies(plan: FreePlan, *, deadline: float) -> None:
    try:
        outcomes = reap_idle_isolated_databases(worktree_root(), deadline=deadline)
    except Exception:
        logger.exception("sweep_artifacts: idle database reclaim failed")
        plan.steps.append("FAILED idle database reclaim — see logs")
        return
    reclaimed = sum(line.startswith("RECLAIMED") for line in outcomes)
    plan.steps.append(f"IDLE database copies: {reclaimed} reclaimed")
    if outcomes:
        refusal = next((line for line in outcomes if line.startswith("REFUSED")), "")
        plan.lane_refusals["idle databases"] = "" if reclaimed else refusal
    plan.steps.extend(sampled(tuple(outcomes)))


def _sweep_worker_scratch(plan: FreePlan, *, marker: "ResourcePressureMarker", deadline: float) -> None:
    if os.environ.get(ROLE_SETTING) != "worker":
        return
    _sweep_abandoned_run_dirs(plan, deadline=deadline)
    _sweep_transcripts(plan, deadline=deadline)
    temp_roots = (str(Path("/", "tmp")), "scratch_tmp_cursor"), (str(Path("/", "var", "tmp")), "scratch_var_tmp_cursor")
    # Last, so a backlog of workspace scratch never starves the temp roots of their share of the pass.
    for root, cursor_field, sweep in (
        *((root, field, partial(sweep_scratch, configured_root=root)) for root, field in temp_roots),
        ("workspace root", "scratch_workspace_cursor", sweep_workspace_scratch),
    ):
        if time.monotonic() >= deadline:
            plan.steps.append(f"DEFER worker scratch {root} — pass budget exhausted")
            break
        try:
            result = sweep(apply=True, deadline=deadline, start_after=getattr(marker, cursor_field))
        except Exception:
            logger.exception("sweep_artifacts: worker scratch sweep failed at %s", root)
            plan.steps.append(f"FAILED worker scratch {root} — see logs")
            continue
        plan.reclaimed_gb += result.reclaimed_bytes / GIB
        if sweep is sweep_workspace_scratch:
            plan.lane_refusals["workspace scratch"] = result.probe_gap if result.refused else ""
        plan.steps.append(f"worker scratch {result.summary}")
        if not result.refused and (result.last_checked_path or not result.probe_gap):
            setattr(
                marker,
                cursor_field,
                result.last_checked_path if result.stopped_early else "",
            )
            marker.save(update_fields=[cursor_field])
        if result.refused:
            plan.steps.append(f"NEEDS OWNER: worker scratch {root} could not be checked — {result.probe_gap}")


def _sweep_transcripts(plan: FreePlan, *, deadline: float) -> None:
    plan.steps.append("transcripts past their retention:")
    try:
        plan.reclaimed_gb += reclaim_old_transcripts(
            plan, deadline=min(deadline, time.monotonic() + SWEEP_BUDGET_SECONDS)
        )
    except Exception:
        logger.exception("sweep_artifacts: transcript sweep failed")
        plan.steps.append("FAILED transcript sweep — see logs")


def _sweep_abandoned_run_dirs(plan: FreePlan, *, deadline: float) -> None:
    for root in disposable_roots():
        if time.monotonic() >= deadline:
            plan.steps.append("DEFER run scratch — pass budget exhausted")
            break
        try:
            result = sweep_run_scratch(root, deadline=deadline)
        except Exception:
            logger.exception("sweep_artifacts: run scratch sweep failed at %s", root)
            plan.steps.append(f"FAILED run scratch {root} — see logs")
            continue
        plan.reclaimed_gb += result.freed_bytes / GIB
        plan.steps.append(f"run scratch: freed {result.freed_bytes} bytes across {result.removed} dirs at {root}")
        if result.refusal:
            plan.steps.append(f"SKIP run scratch {root} — {result.refusal}")


def _reap_idle_unregistered_checkouts(plan: FreePlan, *, deadline: float) -> None:
    """Checkouts no ticket row owns, idle past the artifact window, clean and fully pushed: removed whole."""
    if os.environ.get(ROLE_SETTING) != "worker":
        return
    table = read_process_table()
    plan.lane_refusals["unregistered checkouts"] = refusal = table.eviction_refuse_reason()
    if refusal:
        report_blind_once("unregistered-checkout-reap", refusal)
        plan.steps.append(f"SKIP idle unregistered checkouts — {refusal}")
        return
    try:
        outcomes = reap_orphan_raw_worktrees(
            clone_root(), idle_days=ARTIFACT_IDLE_DAYS, deadline=deadline, process_table=table
        )
    except Exception:
        logger.exception("sweep_artifacts: unregistered checkout reap failed — swallowed")
        plan.steps.append("FAILED unregistered checkout reap — see logs")
        return
    reaped = tuple(line for line in outcomes if line.startswith("Reaped"))
    plan.steps.append(f"REAP idle unregistered checkouts: {len(reaped)} removed, {len(outcomes) - len(reaped)} kept")
    plan.steps.extend(f"  {line}" for line in sampled(tuple(outcomes)))
    left = [line.removeprefix("SKIPPED orphan ") for line in outcomes if line.startswith("SKIPPED orphan ")]
    unchecked = any(line.startswith(("SKIPPED clone", "DEFERRED")) for line in outcomes)
    record_left(StaleKind.UNREGISTERED_CHECKOUT, left, complete=not unchecked)


def _release_redundant_refs(plan: FreePlan, *, marker: "ResourcePressureMarker", deadline: float) -> None:
    """Refs in the worker's clones that a remote already holds: deleted, and whatever deletion failed reported."""
    if os.environ.get(ROLE_SETTING) != "worker":
        return
    sweeps: tuple[tuple[StaleKind, Callable[..., RefSweep]], ...] = (
        (StaleKind.MERGED_BRANCH, delete_landed_branches),
        (StaleKind.RESUME_REF, release_redundant_resume_refs),
    )
    for kind, sweep_refs in sweeps:
        if time.monotonic() >= deadline:
            plan.steps.append(f"DEFER {kind} — pass budget exhausted")
            return
        _release_refs_of(plan, kind, sweep_refs, deadline=deadline)
        persist_plan(marker, plan, field_name="last_artifact_plan", caller="sweep_artifacts")


def _release_refs_of(plan: FreePlan, kind: StaleKind, sweep_refs: Callable[..., RefSweep], *, deadline: float) -> None:
    try:
        sweep = sweep_refs(clone_root(), deadline=deadline)
    except Exception:
        logger.exception("sweep_artifacts: %s sweep failed — swallowed", kind)
        plan.steps.append(f"FAILED {kind} sweep — see logs")
        return
    plan.steps.append(f"DELETE {kind} a remote already holds: {sweep.summary}")
    plan.steps.extend(f"  {line}" for line in sampled((*sweep.left, *sweep.kept, *sweep.unchecked)))
    record_left(kind, sweep.left, complete=not sweep.unchecked)


def _sweep_shipping_copies(plan: FreePlan, *, deadline: float) -> None:
    """The worker's bare copies of each forge repository, never repacked: one idle a week goes whole."""
    if os.environ.get(ROLE_SETTING) != "worker":
        return
    if time.monotonic() >= deadline:
        plan.steps.append("DEFER shipping copies — pass budget exhausted")
        return
    try:
        removed = MirrorRoot.establish().sweep(MIRROR_IDLE_SECONDS)
    except (MirrorRefusalError, OSError) as exc:
        plan.steps.append(f"SKIP shipping copies — {exc}")
        return
    plan.steps.append(f"SWEEP shipping copies idle a week or left by interrupted work: {len(removed)} removed")
    plan.steps.extend(f"  {name}" for name in sampled(tuple(removed)))


def _release_orphan_env_dirs(plan: FreePlan, *, deadline: float) -> None:
    try:
        outcomes = reap_orphan_isolated_worktree_roots(worktree_root(), deadline=deadline)
    except Exception:
        logger.exception("sweep_artifacts: orphan env-dir reap failed — swallowed")
        plan.steps.append("SKIP orphan env-dir release — the reaper raised (see logs)")
        return
    failed = tuple(line for line in outcomes if line.startswith("FAILED"))
    released = tuple(line for line in outcomes if not line.startswith(("KEPT", "FAILED")))
    kept = len(outcomes) - len(released) - len(failed)
    plan.steps.append(f"RELEASE orphan env dirs: {len(released)} released, {len(failed)} failed, {kept} kept")
    for line in sampled(released + failed):
        plan.steps.append(f"  {line}")
    for reason, count in kept_reason_counts(outcomes):
        plan.steps.append(f"  kept {count}: {reason}")


def _append_artifact_steps(plan: FreePlan, eviction: ArtifactEvictionPlan) -> None:
    for line in sampled(eviction.excluded):
        plan.steps.append(f"  venue scope: {line}")
    if eviction.refusal:
        plan.steps.append(f"SKIP artifact eviction — {eviction.refusal}")
        return
    plan.steps.append(
        f"EVICT dormant artifacts: considered={eviction.considered} evicting={len(eviction.candidates)} "
        f"kept={len(eviction.kept)} deferred={len(eviction.deferred)}"
    )
    for line in sampled(eviction.kept):
        plan.steps.append(f"  keep {line}")
    for line in sampled(eviction.deferred):
        plan.steps.append(f"  defer {line}")
    for gap in sampled(eviction.gaps):
        plan.steps.append(f"  ERROR checkout enumeration incomplete — {gap}")
    plan.estimated_reclaim_gb += eviction.estimated_bytes / GIB


def _surveyed_artifacts(
    payload: ActionPayload, *, budget_seconds: float = ARTIFACT_PASS_BUDGET_SECONDS
) -> ArtifactEvictionPlan:
    try:
        return plan_artifact_eviction(
            worktree_root(), idle_days=pressure_idle_days(payload), budget_seconds=budget_seconds
        )
    except Exception as exc:
        logger.exception("sweep_artifacts: artifact survey failed — swallowed")
        return ArtifactEvictionPlan(refusal=f"the artifact survey raised ({exc})")


__all__ = ["ARTIFACT_PASS_BUDGET_SECONDS", "sweep_artifacts"]

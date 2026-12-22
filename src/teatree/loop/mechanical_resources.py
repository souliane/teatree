"""Resource-pressure freeing handler — the executor for ``resource.cleanup_needed``.

Split out of :mod:`teatree.loop.mechanical` so the ladder (cache purge,
dormant-artifact eviction, the done-worktree sweep, the
transcript sweep, idle-container stop) lives in one self-describing module; ``mechanical.py`` registers the entry
point in ``HANDLERS``.

The worktree sweep verifies completed tickets before reclaiming their checkouts.

Contract — every step is dry-run-first and best-effort. (1) Compute the
freeing *plan* (candidate paths/targets + byte estimates) and persist it to
``ResourcePressureMarker.last_plan`` BEFORE executing, so the plan is recorded
before a safe reclaim begins. The loss-free artifact sweep is its own pass in :mod:`teatree.loop.mechanical_artifacts`,
recording to its own marker field; the plan primitives both share are in
:mod:`teatree.loop.mechanical_plan`.
(2) Execute only the safe steps, skipping on any ambiguity.
(3) Every subprocess / IO failure
is swallowed and logged — a cleanup failure can never crash the tick. (4) Re-measure after a freeing pass and
stamp ``last_freed_at`` so the scanner's anti-thrash rate-limit holds.

Hard guards (never bypassable): curated memory under ``~/.claude/projects`` is
NEVER deleted, and the transcript step removes a session file there only in a state
the shared classifier calls deletable; ``~/.cache/prek`` is NEVER auto-purged (unknown
rebuild semantics) because ``DISK_CACHE_ALLOWLIST`` does not list it; the active session's worktree (CWD) and the
claude-CLI process ancestry are never reclaim candidates.
"""

import logging
import os
import shutil
import time
import uuid
from pathlib import Path
from typing import TYPE_CHECKING

from django.utils import timezone

from teatree.config import worktree_root
from teatree.core.cleanup.disk_usage import dir_size_gb
from teatree.loop.dispatch import ActionPayload
from teatree.loop.mechanical_plan import FreePlan, persist_plan
from teatree.loop.reclaim_yield import reclaim_yield_steps
from teatree.loop.tick_budget import pass_budget_seconds
from teatree.loop.transcript_reclaim_step import reclaim_old_transcripts
from teatree.utils.run import CommandFailedError, run_allowed_to_fail

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from teatree.core.models.resource_pressure_marker import ResourcePressureMarker

# Paths that must NEVER be auto-removed regardless of the allow-list, because
# they hold irreplaceable state. ``~/.claude/projects`` is session memory.
_PROTECTED_DISK_PATHS: tuple[str, ...] = ("~/.claude/projects",)

#: Neither prek (unknown rebuild cost) nor ``uv`` (pruned by ``uv cache prune``) is listed.
DISK_CACHE_ALLOWLIST: tuple[str, ...] = (
    "~/.cache/pre-commit",
    "~/.cache/puppeteer",
    "~/.cache/codex-runtimes",
    "~/.cache/go-build",
)

_STALE_STATUSLINE_DAYS = 2
DISK_PASS_BUDGET_SECONDS = 60.0
DISK_RECLAIM_LEASE = "disk-reclaim"
#: Above the longest pass either caller runs (the loop's 60 s, the deploy verb's 240 s), so a live pass keeps it.
DISK_RECLAIM_LEASE_SECONDS = 600
_STATUSLINE_STEP = 2
_DONE_WORKTREES_STEP = 3

# The well-known statusline scratch dir. A module constant so it is patchable
# in tests without monkeypatching ``pathlib.Path`` itself.
_STATUSLINE_DIR = Path("/tmp/claude-statusline")  # noqa: S108 — fixed agent-controlled path, not user input


def free_resources(payload: ActionPayload) -> None:
    """Run the freeing ladder for the ``resource.cleanup_needed`` signal.

    A step that raises ends the pass there: ``_execute_mechanical`` records it in the
    tick's errors, and the plan persisted before execution survives on the marker.
    """
    from teatree.core.models import LoopLease

    resource = str(payload.get("resource", ""))
    if resource == "ram":
        _run_pass(_plan_ram(), payload)
        return
    if resource != "disk":
        logger.warning("free_resources: unknown resource %r — nothing to do", resource)
        return
    owner = f"disk-reclaim-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    if not LoopLease.objects.acquire(DISK_RECLAIM_LEASE, owner=owner, lease_seconds=DISK_RECLAIM_LEASE_SECONDS):
        _record_skip("SKIP disk reclaim — another disk reclaim is running (the loop tick or `t3 worker reclaim`)")
        return
    try:
        _run_pass(_plan_disk(), payload)
    finally:
        LoopLease.objects.release(DISK_RECLAIM_LEASE, owner=owner)


def _record_skip(line: str) -> None:
    from teatree.core.models.resource_pressure_marker import ResourcePressureMarker

    persist_plan(
        ResourcePressureMarker.load(),
        FreePlan(resource="disk", steps=[line]),
        field_name="last_plan",
        caller="free_resources",
    )


def _run_pass(plan: FreePlan, payload: ActionPayload) -> None:
    from teatree.core.models.resource_pressure_marker import ResourcePressureMarker

    resource = plan.resource
    marker = ResourcePressureMarker.load()
    persist_plan(marker, plan, field_name="last_plan", caller="free_resources")
    if resource == "disk":
        complete = _execute_disk(plan, payload, marker)
    else:
        _execute_ram()
        complete = True
    if resource == "disk" and complete:
        plan.steps.extend(reclaim_yield_steps(marker, reclaimed_gb=plan.reclaimed_gb, payload=payload))
    persist_plan(marker, plan, field_name="last_plan", caller="free_resources")
    if not complete:
        return
    marker.last_freed_at = timezone.now()
    marker.save(update_fields=["last_freed_at", "last_plan"])
    logger.info("free_resources(%s) reclaimed ~%.2f GB", resource, plan.reclaimed_gb)


# ---------------------------------------------------------------------------
# Disk ladder
# ---------------------------------------------------------------------------


def _plan_disk() -> FreePlan:
    plan = FreePlan(resource="disk")
    for path in _resolve_disk_allowlist():
        # An entry that names nothing is reported as ABSENT rather than as a
        # 0.00 GB purge: the two read identically in the plan, so a stale
        # allow-list looks exactly like a cache that is already clean, and the
        # CRITICAL alarm re-fires every tick with no way to see why it reclaims
        # nothing.
        if not Path(path).expanduser().is_dir():
            plan.steps.append(f"SKIP cache {path} (absent — nothing here to reclaim; is this entry stale?)")
            continue
        size_gb = _dir_size_gb(path)
        plan.steps.append(f"PURGE cache {path} (~{size_gb:.2f} GB)")
        plan.estimated_reclaim_gb += size_gb
    plan.steps.append("RUN uv cache prune")
    plan.steps.append(f"CLEAN /tmp/claude-statusline entries older than {_STALE_STATUSLINE_DAYS}d")
    plan.steps.append("REAP worktrees whose ticket is done and whose every change is redundant")
    return plan


def _resolve_disk_allowlist() -> list[str]:
    """Expand the allow-list, dropping every entry that OVERLAPS a protected root.

    Containment is tested in both directions because ``_purge_dir`` is a
    recursive ``rmtree``: an entry INSIDE a protected path is part of the state
    that path protects, and an entry CONTAINING one takes it down with it. An
    exact-equality guard sees neither — ``~/.claude`` is not ``~/.claude/projects``.
    """
    resolved: list[str] = []
    protected = {Path(p).expanduser().resolve() for p in _PROTECTED_DISK_PATHS}
    for entry in DISK_CACHE_ALLOWLIST:
        candidate = Path(entry).expanduser()
        try:
            real = candidate.resolve()
        except OSError:
            continue
        if any(_is_within(real, guarded) or _is_within(guarded, real) for guarded in protected):
            logger.warning("free_resources: refusing to purge protected path %s", entry)
            continue
        resolved.append(str(candidate))
    return resolved


def _execute_disk(plan: FreePlan, payload: ActionPayload, marker: "ResourcePressureMarker") -> bool:
    steps = ("allowlisted caches", "uv cache", "statusline scratch", "done worktrees", "old transcripts")
    cursor = marker.disk_reclaim_cursor % len(steps)
    budget = pass_budget_seconds(payload.get("budget_seconds"), ceiling=DISK_PASS_BUDGET_SECONDS)
    deadline = time.monotonic() + budget
    for index in range(cursor, len(steps)):
        if time.monotonic() >= deadline:
            plan.steps.append(
                f"DEFER {steps[index]} and {len(steps) - index - 1} later step(s) — pass budget exhausted"
            )
            return False
        try:
            if index == 0:
                plan.reclaimed_gb += sum(_purge_dir(path) for path in _resolve_disk_allowlist())
            elif index == 1:
                _run_uv_cache_prune()
            elif index == _STATUSLINE_STEP:
                _clean_stale_statusline()
            elif index == _DONE_WORKTREES_STEP:
                _reap_done_worktrees(plan, marker, deadline=deadline)
            else:
                plan.reclaimed_gb += reclaim_old_transcripts(plan, deadline=deadline)
        except Exception as exc:
            plan.steps.append(f"FAILED {steps[index]}: {exc}")
            persist_plan(marker, plan, field_name="last_plan", caller="free_resources")
            raise
        if plan.unfinished:
            plan.steps.append(f"DEFER {steps[index]} — {plan.unfinished}; the next pass retries it")
            plan.unfinished = ""
            return False
        plan.steps.append(f"DONE {steps[index]}")
        marker.disk_reclaim_cursor = index + 1 if index + 1 < len(steps) else 0
        marker.last_plan = plan.render()
        marker.save(update_fields=["disk_reclaim_cursor", "last_plan"])
    return True


def _reap_done_worktrees(plan: FreePlan, marker: "ResourcePressureMarker", *, deadline: float) -> None:
    """Reap the next slice of worktrees whose ticket is done and whose every change is redundant.

    The slice resumes after the last row an earlier pass handled, so a sweep longer than
    one pass finishes over several passes instead of restarting and being cut off each time.
    """
    from teatree.loop.done_worktree_slice import reap_done_worktree_slice

    try:
        sliced = reap_done_worktree_slice(marker, worktree_root(), deadline=deadline)
    except Exception:
        logger.exception("free_resources: done-worktree sweep failed — swallowed")
        plan.steps.append("  → done-worktree sweep failed (see logs)")
        return
    plan.steps.extend(f"  → {line}" for line in sliced.lines)
    plan.steps.append(f"  → done-worktree sweep handled {sliced.handled} worktree row(s)")
    if not sliced.finished:
        plan.unfinished = f"rows remain after wt#{marker.disk_reclaim_worktree_cursor}"


def _purge_dir(path: str) -> float:
    """Remove the cache DIRECTORY itself; return the GB that actually left the disk.

    ``rmtree`` takes the directory, not just its contents, so an allow-list entry
    is only safe for a cache whose owner recreates its own root on next use. The
    yield is re-read after the delete: a purge the filesystem refused must extend
    the zero-yield streak, not reset it.
    """
    target = Path(path).expanduser()
    if not target.is_dir():
        return 0.0
    before = _dir_size_gb(str(target))
    shutil.rmtree(target, ignore_errors=True)
    return max(before - _dir_size_gb(str(target)), 0.0)


def _dir_size_gb(path: str) -> float:
    target = Path(path).expanduser()
    return dir_size_gb(target) if target.is_dir() else 0.0


def _run_uv_cache_prune() -> None:
    uv = shutil.which("uv")
    if uv is None:
        return
    _run([uv, "cache", "prune"], timeout=120)


def _clean_stale_statusline() -> None:
    base = _STATUSLINE_DIR
    if not base.is_dir():
        return
    cutoff = timezone.now().timestamp() - _STALE_STATUSLINE_DAYS * 86400
    for entry in base.iterdir():
        try:
            if entry.is_file() and entry.stat().st_mtime < cutoff:
                entry.unlink()
        except OSError:
            continue


# ---------------------------------------------------------------------------
# RAM ladder
# ---------------------------------------------------------------------------


def _plan_ram() -> FreePlan:
    plan = FreePlan(resource="ram")
    idle = _idle_containers()
    for cid in idle:
        plan.steps.append(f"STOP/prune idle container {cid}")
    plan.steps.append("RUN docker container prune -f (exited only)")
    return plan


def _execute_ram() -> None:
    for cid in _idle_containers():
        _stop_container(cid)
    _docker_container_prune()


def _idle_containers() -> list[str]:
    out = _docker(
        "ps",
        "-a",
        "--filter",
        "status=exited",
        "--filter",
        "status=created",
        "--format",
        "{{.ID}}",
    )
    if out is None:
        return []
    return [line.strip() for line in out.splitlines() if line.strip()]


def _stop_container(container_id: str) -> None:
    _docker("stop", container_id)


def _docker_container_prune() -> None:
    _docker("container", "prune", "-f")


def _docker(*args: str) -> str | None:
    docker = shutil.which("docker")
    if docker is None:
        return None
    return _run([docker, *args], timeout=120)


# ---------------------------------------------------------------------------
# Process kill (flag-gated, destructive, session-protected, SIGTERM only)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def _run(cmd: list[str], *, cwd: Path | None = None, timeout: float = 60) -> str | None:
    """Run a fully-resolved command; ``None`` on any non-zero exit or failure.

    Centralises the subprocess invocation on ``run_allowed_to_fail`` (the
    project's S603/S607-vetted wrapper). The caller always passes an absolute
    binary path (resolved via ``shutil.which``), so there is no partial-path
    or untrusted-input concern. Any timeout / OS error / non-zero exit maps to
    ``None`` so every caller stays best-effort.
    """
    try:
        result = run_allowed_to_fail(cmd, expected_codes=None, cwd=cwd, timeout=timeout)
    except (OSError, CommandFailedError):
        return None
    except Exception:
        logger.exception("free_resources: subprocess %s raised", cmd[0])
        return None
    if result.returncode != 0:
        return None
    return result.stdout


def _is_within(child: Path, ancestor: Path) -> bool:
    """True iff *child* is the same as or nested under *ancestor* (resolved)."""
    try:
        resolved = ancestor.resolve()
    except OSError:
        return False
    return resolved == child or resolved in child.parents


__all__ = ["FreePlan", "free_resources"]

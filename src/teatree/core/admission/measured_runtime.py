import fcntl
import json
import logging
import os
import time
from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING

from teatree.config import worktree_root
from teatree.core.admission.generation_admission import generation_standing
from teatree.core.admission.measured_admission import (
    EMERGENCY_SEAT_CAP,
    METRIC_MAX_AGE_SECONDS,
    MIN_SAMPLES,
    WINDOW_SECONDS,
    AdmissionContext,
    Decision,
    Metric,
    Sample,
    capacity_danger,
    decide,
    reader_bound,
)
from teatree.core.admission.measured_host import (
    CGROUP_ROOT_SETTING,
    HOST_PROC_SETTING,
    POOL_CGROUP_SETTING,
    LinuxSampler,
)
from teatree.core.admission.runtime_hooks import hooks
from teatree.deploy_roles import in_control_plane
from teatree.paths import data_dir_root
from teatree.request_cache import request_scope

if TYPE_CHECKING:
    from teatree.core.managers_admission import RunPlaces

logger = logging.getLogger(__name__)


def run_places() -> "RunPlaces | None":
    return hooks.capacity() if hooks.capacity is not None else None


def capacity_inputs() -> int | None:
    if (places := run_places()) is None:
        return None
    return EMERGENCY_SEAT_CAP if places.total is None else places.total


def _samples(state: dict) -> list[Sample]:
    return [
        Sample(row["at"], {name: Metric(**value) for name, value in row["metrics"].items()})
        for row in state.get("samples", [])
    ]


_REPORT_ONLY: ContextVar[bool] = ContextVar("teatree_admission_report_only", default=False)


@contextmanager
def report_only() -> Generator[None]:
    """For a command that only reports: capacity reads answer the recorded decision and write nothing."""
    token = _REPORT_ONLY.set(True)
    try:
        yield
    finally:
        _REPORT_ONLY.reset(token)


@request_scope()
def read_capacity(running: int) -> Decision:
    now = time.time()
    slots = capacity_inputs()
    if _REPORT_ONLY.get():
        return _reader_decision(now, running, slots)
    # No samples: decide() answers metrics-unavailable before the settle interval is read.
    fallback = decide(
        [], AdmissionContext(now=now, running=running, slots=slots, previous=1, changed_at=now, settle_seconds=0)
    )
    contended = False
    try:
        root = data_dir_root()
        root.mkdir(parents=True, exist_ok=True)
        with (root / "admission-measurements.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                contended = True
            else:
                return _read_locked(root, now, running, slots)
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        logger.exception("measured admission state unreadable; nothing in it is trusted")
    return _unread_decision(now, running, fallback, persisted_bound=reader_bound(slots) if contended else None)


def _unread_decision(now: float, running: int, fallback: Decision, *, persisted_bound: int | None) -> Decision:
    """The decision when this process could not measure: its own recent peril, another reader's, or one seat.

    Only lock contention trusts the persisted decision (another reader is measuring right now); a state that
    failed to read or parse is not trusted at all.
    """
    last = _PROCESS_PERIL["last"]
    state = _fresh_state(now) if persisted_bound is not None else None
    if last is not None and 0 <= now - last[1] <= WINDOW_SECONDS:
        # This process measured a peril whose state may not have been written: it outranks any older file.
        # The newer measurement's evidence wins, aged to now.
        reason = str((state or {}).get("reason") or "")
        measured_at = (state or {}).get("peril_at") if reason.startswith("peril") else (state or {}).get("decided_at")
        file_is_newer = state is not None and float(measured_at or 0) >= last[1]
        source = state if file_is_newer else {"inputs": last[2], "decided_at": last[1]}
        return Decision(
            min(fallback.bound, running), last[0], fallback.bound, hold=True, inputs=_aged_inputs(source, now)
        )
    if persisted_bound is not None and (persisted := _persisted_decision(now, persisted_bound)) is not None:
        return persisted
    return fallback


#: The last peril this process measured: (reason, measured at). It refuses in this process even when the
#: state file could not be written; other processes learn of a peril only through that file.
_PROCESS_PERIL: dict[str, tuple[str, float, dict] | None] = {"last": None}
ADMISSION_SETTLE_SECONDS = 60


def recorded_bound() -> int:
    """The bound a recorded count is clamped to (one nominal seat if the slot probe cannot be read)."""
    try:
        slots = capacity_inputs()
    except Exception:
        logger.warning("slot probe unreadable; recorded count bounded to one nominal seat", exc_info=True)
        return 1
    return reader_bound(slots)


def _fresh_state(now: float) -> dict | None:
    """The persisted decision while it is fresh: decided within the metric age limit.

    Freshness is the decision's own time. The sample history is thinned to one sample per interval,
    so its last row can be older than (or less complete than) the evidence the decision used.
    """
    try:
        state = json.loads((data_dir_root() / "admission-measurements.json").read_text())
        decided_at = float(state["decided_at"])
        peril_at = state.get("peril_at")
        peril_expired = (
            str(state.get("reason") or "").startswith("peril")
            and peril_at is not None
            and now - float(peril_at) > WINDOW_SECONDS
        )
        if peril_expired:
            return None  # one window after its measurement a peril no complete reading confirmed is over
        if 0 <= now - decided_at <= METRIC_MAX_AGE_SECONDS:
            return state
        # A peril stays in force for one window from when it was measured, even when no later write could
        # refresh the decision time (a full disk is itself a peril): only a complete reading clears it.
        peril_at = state.get("peril_at")
        in_peril = str(state.get("reason") or "").startswith("peril") and peril_at is not None
        if in_peril and 0 <= now - float(peril_at) <= WINDOW_SECONDS:
            return state
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        logger.debug("persisted admission decision unreadable", exc_info=True)
    return None


def _aged_inputs(state: dict, now: float) -> dict[str, dict[str, float | str | None]]:
    """The persisted inputs with each age advanced to *now*; malformed entries are dropped, never trusted."""
    inputs = state.get("inputs")
    if not isinstance(inputs, dict):
        return {}
    elapsed = max(0.0, now - float(state.get("decided_at", now)))
    aged: dict[str, dict[str, float | str | None]] = {}
    for name, row in inputs.items():
        if not isinstance(name, str) or not isinstance(row, dict):
            continue
        age = row.get("age")
        aged[name] = {**row, "age": age + elapsed if isinstance(age, (int, float)) else None}
    return aged


def _persisted_decision(now: float, bound: int) -> Decision | None:
    """The last decision another reader persisted, while it is still fresh and well formed."""
    state = _fresh_state(now)
    if state is None:
        return None
    count, reason = state.get("count"), state.get("reason")
    if not isinstance(count, int) or isinstance(count, bool) or count < 0 or not isinstance(reason, str):
        return None
    return Decision(
        min(bound, count), reason, bound, hold=bool(state.get("hold", False)), inputs=_aged_inputs(state, now)
    )


def _reader_decision(now: float, running: int, slots: int | None) -> Decision:
    """The decision of a process that reads the worker's persisted decision and never writes the state or history."""
    fallback = decide(
        [], AdmissionContext(now=now, running=running, slots=slots, previous=1, changed_at=now, settle_seconds=0)
    )
    return _persisted_decision(now, reader_bound(slots)) or fallback


def _read_locked(root: Path, now: float, running: int, slots: int | None) -> Decision:
    path = root / "admission-measurements.json"
    if slots is None:
        # A container without agent slots (the admin, a status read) measures its own cgroup, not the worker's.
        return _reader_decision(now, running, None)
    state = json.loads(path.read_text()) if path.exists() else {}
    peril_at = state.get("peril_at")
    standing = generation_standing(
        now, peril_at=float(peril_at) if peril_at is not None else None, window=WINDOW_SECONDS
    )
    if not standing.measures:
        # A draining or retired worker claims nothing: its falling task count must not pull the box's count down.
        return _reader_decision(now, running, slots)
    settle = ADMISSION_SETTLE_SECONDS
    samples = _samples(state)
    last_swap = state.get("swap")
    sampler = LinuxSampler(
        Path(os.environ.get(HOST_PROC_SETTING, "/proc")),
        Path(os.environ.get(CGROUP_ROOT_SETTING, "/sys/fs/cgroup")),
        workspace=worktree_root(),
        data=data_dir_root(),
        previous_swap=tuple(last_swap) if last_swap else None,
        pool=Path(pool) if (pool := os.environ.get(POOL_CGROUP_SETTING, "").strip()) else None,
        runs_in_pods=in_control_plane(),
    )
    previous_ticks = tuple(state["ticks"]) if state.get("ticks") else None
    current, ticks = sampler.read(now, previous_ticks)
    current.metrics["tasks.running"] = Metric(running, "Task.live seats", now, "host")
    current.metrics.update(_task_evidence(now))
    if samples and not _same_cpu_source(current, samples[-1]):
        current.metrics.pop("cpu.busy", None)
        current.metrics.pop("swap.in", None)
        current.metrics.pop("swap.out", None)
        samples = []
    if (
        ticks == previous_ticks
        and "cpu.busy" not in current.metrics
        and samples
        and (metric := samples[-1].metrics.get("cpu.busy")) is not None
    ):
        current.metrics["cpu.busy"] = metric
    samples = [row for row in samples if 0 < now - row.at <= WINDOW_SECONDS]
    decision = decide(
        [*samples, current],
        AdmissionContext(
            now=now,
            running=running,
            slots=slots,
            previous=state.get("count", 1),
            changed_at=state.get("changed_at", now),
            settle_seconds=settle,
            inherited=standing.inherited,
        ),
    )
    previous_count = state.get("count", 1)
    peril_kept = _unrecovered_peril(state, decision, now, running)
    if peril_kept is not None:
        # The new reading is incomplete: it cannot prove the peril is over, so the peril stands (for at most
        # one window from when it was measured), and the incomplete sample neither replaces it nor joins the
        # history. The decision time is refreshed so every persisted reader keeps refusing as well.
        state.update(count=peril_kept.count, hold=True, inputs=_aged_inputs(state, now), decided_at=now)
        _write_state(path, state)
        return peril_kept
    if decision.reason.startswith("peril"):
        _PROCESS_PERIL["last"] = (decision.reason, now, decision.inputs)
    elif decision.reason not in _INCOMPLETE_READINGS:
        _PROCESS_PERIL["last"] = None  # a complete reading without peril clears it
    changed = previous_count != decision.count
    if not samples or now - samples[-1].at >= min(settle, WINDOW_SECONDS / MIN_SAMPLES):
        samples.append(current)
    state.update(
        samples=[asdict(row) for row in samples],
        ticks=ticks,
        count=decision.count,
        hold=decision.hold,
        reason=decision.reason,
        decided_at=now,
        inputs=decision.inputs,
        peril_at=now if decision.reason.startswith("peril") else state.get("peril_at"),
        changed_at=now if changed else state.get("changed_at", now),
        swap=[current.metrics[name].value for name in ("swap.in.total", "swap.out.total")] + [now]
        if "swap.in.total" in current.metrics and "swap.out.total" in current.metrics
        else None,
    )
    _write_state(path, state)
    if changed:
        logger.info(
            "measured admission count %s -> %s (%s); bound %s; inputs %s",
            previous_count,
            decision.count,
            decision.reason,
            decision.bound,
            decision.inputs,
        )
    return decision


def _write_state(path: Path, state: dict) -> None:
    try:
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(state))
        temporary.replace(path)
    except OSError:
        # The decision was computed from fresh measurements; a failed write must not discard it.
        logger.exception("measured admission state not persisted; returning the computed decision")


#: Readings that cannot prove a peril is over: they keep a recent one instead of replacing it.
_INCOMPLETE_READINGS = frozenset({"metrics-unavailable", "slots-unavailable"})


def _unrecovered_peril(state: dict, decision: Decision, now: float, running: int) -> Decision | None:
    """The recorded peril, when this reading cannot establish recovery and the peril is recent.

    The peril this process measured itself counts too, when it is newer than the file's (its write may
    have failed).
    """
    last = _PROCESS_PERIL["last"]
    if last is not None and float(state.get("peril_at") or 0) < last[1]:
        state = {
            **state,
            "reason": last[0],
            "peril_at": last[1],
            "inputs": last[2],
            "decided_at": last[1],
            "count": min(int(state.get("count", running) or 0), running),
        }
    reason = str(state.get("reason") or "")
    peril_at = state.get("peril_at")
    if decision.reason not in _INCOMPLETE_READINGS or not reason.startswith("peril") or peril_at is None:
        return None
    if not 0 <= now - float(peril_at) <= WINDOW_SECONDS:
        return None
    count = min(decision.bound, max(0, int(state.get("count", 0))), running)
    # The refusal keeps the measurements the peril was found with (its danger line included).
    return Decision(count, reason, decision.bound, hold=True, inputs=_aged_inputs(state, now) or decision.inputs)


def recorded_peril() -> str | None:
    """The persisted peril reason while the decision is fresh, else ``None``.

    In peril the count still covers the tasks already running, so a positive count alone is not
    permission: every dispatcher that reads the persisted decision refuses new work on this.
    """
    now = time.time()
    return _peril(_fresh_state(now), now)


def _peril(state: dict | None, now: float) -> str | None:
    reason = str(state.get("reason") or "") if state is not None else ""
    if reason.startswith("peril"):
        return reason
    last = _PROCESS_PERIL["last"]
    if last is not None and 0 <= now - last[1] <= WINDOW_SECONDS:
        return last[0]
    return None


def recorded_peril_with_evidence() -> str | None:
    """The recorded peril and the measurements behind it (value, source, age, line), for a refusal text."""
    now = time.time()
    state = _fresh_state(now)
    if (reason := _peril(state, now)) is None:
        return None
    last = _PROCESS_PERIL["last"]
    source = state if state is not None and str(state.get("reason") or "") == reason else None
    if source is None and last is not None and last[0] == reason:
        source = {"inputs": last[2], "decided_at": last[1]}
    inputs = _aged_inputs(source, now) if source is not None else {}
    evidence = "; ".join(
        f"{name}={row.get('value')} source={row.get('source')} age={row.get('age')}s danger={row.get('danger')}"
        for name, row in inputs.items()
        if row.get("danger") is not None
    )
    return f"{reason}; {evidence}" if evidence else reason


def recorded_count() -> int:
    """The fresh persisted count, clamped to the current slot bound.

    The count already carries the hold: in peril it is at or below the running tasks (nothing new
    starts); when saturated it does not grow. Expired or missing evidence gives the one nominal seat,
    a recoverable delivery path, never maximum capacity and never above the bound.
    """
    return _count(_fresh_state(time.time()))


def _count(state: dict | None) -> int:
    bound = recorded_bound()
    try:
        count = max(0, int(state["count"])) if state is not None else 1
    except (ValueError, TypeError, KeyError):
        count = 1
    return min(bound, count)


def _task_evidence(now: float) -> dict[str, Metric]:
    from datetime import UTC, datetime

    from django.apps import apps

    from teatree.core.admission.measured_admission import percentile

    attempts = apps.get_model("core", "TaskAttempt")
    rows = list(
        attempts.objects.filter(ended_at__gte=datetime.fromtimestamp(now - WINDOW_SECONDS, tz=UTC))
        .order_by("-ended_at", "-pk")
        .values_list("started_at", "ended_at", "task__status")[:20]
    )
    if not rows:
        return {}
    durations = [(end - start).total_seconds() for start, end, _status in rows]
    observed_at = max(end for _start, end, _status in rows).timestamp()
    return {
        "latency": Metric(percentile(durations), "TaskAttempt.started_at/ended_at", observed_at, "host"),
        "completion": Metric(
            sum(status == "completed" for _start, _end, status in rows) / len(rows),
            "TaskAttempt.task.status",
            observed_at,
            "host",
        ),
    }


def _same_cpu_source(current: Sample, previous: Sample) -> bool:
    left, right = current.metrics.get("cores"), previous.metrics.get("cores")
    return bool(left and right and (left.source, left.scope) == (right.source, right.scope))


def recorded_loop_danger() -> str | None:
    now = time.time()
    return capacity_danger(_aged_inputs(_fresh_state(now) or {}, now))


def recorded_measures() -> tuple[bool, int]:
    now = time.time()
    state = _fresh_state(now)
    return _peril(state, now) is not None, _count(state)

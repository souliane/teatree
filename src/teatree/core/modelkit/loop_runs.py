import os
from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar

from django.db.models import Q

from teatree.core.modelkit.loop_run_registry import (
    LOOP_RUN_DUTIES,
    LOOP_RUN_KINDS,
    PERIODIC_LOOP_PHASES,
    PERIODIC_PHASE_KINDS,
)
from teatree.core.modelkit.phases import normalize_phase, phase_set_spellings

LOOP_RUN_KIND_ENV = "FACTORY_LOOP_RUN_KIND"
RUN_LEASE_PREFIX = "run-lease:"
LOOP_RUN_NUMBER = "loop-"

_kind: ContextVar[str | None] = ContextVar("loop_run_kind", default=None)


def periodic_loop_kind(phase: str | None, loop_duty: str = "") -> str | None:
    canonical = normalize_phase(phase or "")
    if not loop_duty:
        return PERIODIC_PHASE_KINDS.get(canonical)
    if canonical not in LOOP_RUN_DUTIES[require_loop_kind(loop_duty)].contextual_phases:
        msg = f"{loop_duty!r} does not register {canonical!r} as one of its tasks"
        raise ValueError(msg)
    return loop_duty


def periodic_loop_q(kind: str | None = None) -> Q:
    phases = PERIODIC_LOOP_PHASES if kind is None else LOOP_RUN_DUTIES[kind].phases
    return Q(phase__in=phase_set_spellings(phases))


def loop_task_q(kind: str | None = None) -> Q:
    rows = periodic_loop_q(kind)
    duties = LOOP_RUN_DUTIES.items() if kind is None else ((kind, LOOP_RUN_DUTIES[kind]),)
    for name, duty in duties:
        if duty.contextual_phases:
            rows |= Q(loop_duty=name, phase__in=phase_set_spellings(duty.contextual_phases))
    return rows


def loop_run_leases() -> dict[str, str]:
    return {kind: f"{RUN_LEASE_PREFIX}{LOOP_RUN_NUMBER}{kind}" for kind in sorted(LOOP_RUN_KINDS)}


def active_loop_run_kind() -> str | None:
    kind = _kind.get() or os.environ.get(LOOP_RUN_KIND_ENV)
    return require_loop_kind(kind) if kind is not None else None


def require_loop_kind(kind: str) -> str:
    if kind not in LOOP_RUN_KINDS:
        msg = f"unknown loop run duty {kind!r}"
        raise ValueError(msg)
    return kind


@contextmanager
def loop_run_scope(kind: str) -> Generator[None]:
    token = _kind.set(require_loop_kind(kind))
    try:
        yield
    finally:
        _kind.reset(token)

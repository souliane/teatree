"""One normalised pressure scalar the admission decision consults.

It folds the brakes — weekly quota, the 5h window, weekly pace, account exhaustion —
into one value, so a dispatcher can also be told "the quota is at 0.85 of what it can
take".

**1.0 IS each dimension's own existing watermark.** So :data:`HALT_AT` refuses exactly
where one of the brakes would (``tests/teatree_core/test_admission_pressure.py`` pins it
against each predicate). What the fold adds is the range below 1.0 — see
:class:`PressureBand`.

**The signal dataclasses live here, not in the governor.** They are the scalar's
inputs, and the governor's readers produce them; putting them beside the
normalisation is what keeps the dependency one-way
(:mod:`teatree.core.admission_governor` imports this module, never the reverse).

**Nothing here is telemetry.** The scalar is computed at the decision point and
discarded; no table, no span, no emitter. Every value it produces has a named
consumer before it is produced — :func:`~teatree.core.admission_governor.decide_admission`
(HALT), :func:`~teatree.core.agent_admission.agent_admission_verdict` (SHED),
``t3 doctor check``'s box-occupancy line, and the ``admission_pressure`` health
collector that clusters a persistent cause into ONE ``KnownIssue`` row.
"""

from dataclasses import dataclass
from enum import StrEnum

WEEKLY_WINDOW_SECONDS = 7 * 24 * 3600

#: Memory watermarks in GB: below ``RAM_BRAKE`` a provision is held, and it is released only
#: above ``RAM_RESUME``. Absolute rather than per-core because a pytest worker's footprint is
#: a property of the suite, not of the box that runs it.
#:
#: ``4.0`` is the headroom one p90 worker (1.24 GB) plus the OS and page cache need to
#: survive the burst a fresh admission creates. ``6.0`` is one more
#: worker's worth above it — the gap is the hysteresis, so a box hovering at the floor
#: cannot flap admissions on and off.
RAM_BRAKE_FLOOR_GB = 4.0
RAM_RESUME_FLOOR_GB = 6.0

#: A 5h window this spent is an imminent hard rate-limit; retrying into one is pure burn.
SHORT_WINDOW_BRAKE = 0.95
#: Weekly headroom below this is spent — nothing left to admit against.
WEEKLY_WINDOW_BRAKE = 0.99

#: Pace = weekly headroom / weekly runway. Below 1 the burn outruns the window, so the
#: ceiling is scaled down to land AT the reset instead of sprinting to zero. At/below
#: ``PACE_DENY`` there is not enough left to start anything new.
PACE_DENY = 0.1

#: Band thresholds. ``DEGRADE_AT`` is where the continuous intake term is materially clamping and
#: nothing is refused yet; ``ADMISSION_PRESSURE_SHED_AT`` is where the EXPENSIVE agent class is
#: refused while the cheap drain keeps running; ``HALT_AT`` is where every class is refused.
#: Documented in docs/blueprint/admission-governor.md so the behaviour is predictable rather than
#: emergent.
DEGRADE_AT = 0.7
ADMISSION_PRESSURE_SHED_AT = 0.9
HALT_AT = 1.0

#: The brake evaluation order: the rank a halted cause is named in.
BRAKE_PRECEDENCE = (
    "accounts-exhausted",
    "weekly-quota",
    "5h-quota",
    "weekly-pace",
    "metered-lane-parked",
)
#: The cause measured admission stamps on a hold: a machine brake, so seated work keeps its executors.
MEASURED_HOST_CAUSE = "measured-host"
#: The cause a collapsed yield stamps on its denial.
YIELD_COLLAPSE_CAUSE = "yield-collapse"


@dataclass(frozen=True)
class AdmissionDecision:
    """The verdict a dispatcher acts on. ``reason`` is never empty — refusals are visible.

    ``ceiling`` is always a positive bound, never ``None``: an unbounded lane is not a
    state the governor can express, and the floor of 1 means it can never
    deadlock the factory to zero either. "The governor has no opinion" is the ABSENCE of
    a decision — :func:`teatree.loop.admission.governor_verdict` returns ``None`` for a
    failed probe — not a decision carrying an absent ceiling.
    """

    admit: bool
    reason: str
    ceiling: int
    braked: bool
    cause: str = ""


@dataclass(frozen=True)
class QuotaSignal:
    """Live model-quota headroom — the PRIMARY admission signal.

    ``fresh`` is False when no account's headroom is known; the decision then drops the
    weekly-pace scaling — the only part that needs this signal — rather than trusting a
    guess, and bounds the lane on the machine signal alone.
    Utilizations are the BEST (lowest) across usable accounts: the account selector
    already falls through to a non-exhausted account, so the governor asks what the
    healthiest remaining account has left, and ``all_accounts_exhausted`` is the
    separate signal that the fallthrough has nowhere left to go.
    """

    fresh: bool
    all_accounts_exhausted: bool
    weekly_utilization: float
    short_utilization: float
    seconds_to_weekly_reset: float | None


@dataclass(frozen=True)
class MeteredSignal:
    """The METERED lane's own park state — the subscription quota's counterpart.

    The two families are mutually exclusive by lane selection at the caller, so only one
    ever contributes components to a given decision. ``fresh`` is False when this dispatch
    does not ride the metered lane; it then contributes nothing, which is what "does not
    apply" already means here.

    ``parked`` is an uncleared metered ``UsageWindowState`` — a provider that has already
    REFUSED the lane, which reads a flat 1.0.
    """

    fresh: bool
    parked: bool = False
    park_detail: str = ""


@dataclass(frozen=True)
class MachineSignal:
    """Box load and memory. ``ram_available_gb`` is ``None`` when unread.

    ``memory_cap_gb`` is the cgroup ceiling ``ram_available_gb`` was measured INSIDE, and
    is a configuration fact rather than pressure (see :func:`resume_ceiling_conflict`).
    ``None`` means either uncapped or "this reading is not cgroup-scoped", and the reader is
    the one that knows which — :func:`~teatree.core.admission_governor.read_machine_signal`
    supplies the cap only when the reading it took actually came from that cgroup, since
    pairing a host-scoped reading with a container's cap would diagnose the wrong thing.
    """

    cores: int
    load1: float
    ram_available_gb: float | None
    memory_cap_gb: float | None = None
    #: The cores ``load1`` was measured across, when that differs from the execution
    #: capacity in ``cores`` — a host load average read from inside a CPU-capped container.
    load_cores: int | None = None
    source: str = ""
    memory_source: str = ""

    @property
    def load_scope_cores(self) -> int:
        return max(1, self.load_cores or self.cores)


#: The quota signal that contributes NOTHING — ``fresh=False`` being what "does not apply"
#: already means here, for an unreadable reading and for a dimension this decision is not
#: judged against alike. Two callers stand a dimension down: the lane selector, when the
#: dispatch authenticates through a lane the subscription fleet says nothing about, and
#: ``pressure_for``, when the operator has turned the token brakes off. Neither
#: needs a mechanism of its own — an absent component is an absent component.
UNREAD_QUOTA = QuotaSignal(
    fresh=False,
    all_accounts_exhausted=False,
    weekly_utilization=0.0,
    short_utilization=0.0,
    seconds_to_weekly_reset=None,
)


class PressureBand(StrEnum):
    """What degrades at each threshold — the ordering the six separate ``if``s could not express.

    ``FULL`` nothing degrades. ``DEGRADED`` intake concurrency tightens on the worst
    dimension (a continuous term, not a cliff — this band names where it starts to bite).
    ``SHED`` refuses the EXPENSIVE agent class while the CHEAP review/ship lanes that
    RETIRE work keep draining; that asymmetry is the whole point, since refusing the
    drain alongside the class that filled the box would hold the brake on. ``HALT``
    refuses every class; in-flight work is never killed, only new admissions refused.
    """

    FULL = "full"
    DEGRADED = "degraded"
    SHED = "shed"
    HALT = "halt"

    @classmethod
    def for_value(cls, value: float, *, shed_at: float) -> "PressureBand":
        """Classify *value*; ``shed_at == HALT_AT`` collapses SHED into HALT (the rollback lever)."""
        if value >= HALT_AT:
            return cls.HALT
        if value >= shed_at:
            return cls.SHED
        if value >= DEGRADE_AT:
            return cls.DEGRADED
        return cls.FULL


@dataclass(frozen=True, slots=True)
class PressureComponent:
    """One dimension's normalised utilisation, and the sentence a refusal on it reads.

    ``detail`` is the brake's own wording, carried rather than regenerated so every
    refusal on it reads the same.
    """

    name: str
    value: float
    detail: str


@dataclass(frozen=True, slots=True)
class AdmissionPressure:
    """The scalar, its inputs named, and the band it lands in.

    ``components`` is empty when nothing was readable — a probe that cannot answer must
    never raise the pressure, so that reads ``0.0`` / ``FULL`` and the caller falls back
    to whatever it does without an opinion. That is the same direction every unknown
    takes here, and the reason ``reason`` degrades to ``""`` rather than inventing one.
    """

    components: tuple[PressureComponent, ...]
    shed_at: float = ADMISSION_PRESSURE_SHED_AT

    @property
    def value(self) -> float:
        return max((component.value for component in self.components), default=0.0)

    @property
    def dominant(self) -> PressureComponent | None:
        """The one cause a refusal names, so N observations of it report as ONE incident.

        Among components that have REACHED :data:`HALT_AT`, :data:`BRAKE_PRECEDENCE`
        ranks the causes: an exhausted fleet still wins over its collapsed pace, even when
        pace has a higher numeric value.
        Below HALT nothing was ever named, so there is no order to preserve and the
        worst dimension is simply the worst one.
        """
        if not self.components:
            return None
        halted = [component for component in self.components if component.value >= HALT_AT]
        if halted:
            return min(halted, key=lambda component: BRAKE_PRECEDENCE.index(component.name))
        return max(self.components, key=lambda component: component.value)

    @property
    def band(self) -> PressureBand:
        return PressureBand.for_value(self.value, shed_at=self.shed_at)

    @property
    def reason(self) -> str:
        dominant = self.dominant
        return dominant.detail if dominant is not None else ""


def weekly_pace(quota: QuotaSignal) -> float:
    """Weekly headroom divided by weekly runway — 1.0 is exactly on pace.

    Above 1 the window is being under-spent (there is room to raise admissions); below 1
    the burn outruns the reset and admissions are paced down to land at it. An unknown
    reset is treated as a FULL window remaining, the conservative reading: it makes the
    runway look long, so the pace looks tight, so the ceiling tightens.
    """
    headroom = max(0.0, 1.0 - quota.weekly_utilization)
    seconds = WEEKLY_WINDOW_SECONDS if quota.seconds_to_weekly_reset is None else quota.seconds_to_weekly_reset
    runway = min(1.0, max(seconds, 0.0) / WEEKLY_WINDOW_SECONDS)
    if runway <= 0:
        return 1.0
    return headroom / runway


def resume_ceiling_conflict(cap_gb: float | None) -> str | None:
    """Why *cap_gb* makes :data:`RAM_RESUME_FLOOR_GB` unreachable, or ``None`` when it does not.

    A braked governor holds itself to the RESUME floor, so a cgroup capped at or below
    that floor can never re-admit: the condition is unsatisfiable even with the container
    completely EMPTY. That is an impossible CONFIGURATION rather than pressure, and no
    amount of waiting or idling clears it — which is why it has to be named rather than
    discovered from a queue that never drains.

    ``RamHeadroom.box_watermark_mib`` already drops a cgroup below the agent-workload
    floor (4 GiB) as out of scope, so the unrecoverable band this names is the gap
    between that floor and :data:`RAM_RESUME_FLOOR_GB` — a cap of 5 GiB is judged
    box-wide AND can never rise above a 6 GiB resume floor. ``None`` for *cap_gb* is uncapped or out-of-scope, neither
    of which conflicts.

    The band has ONE end, and *cap_gb* must already be SCOPE-QUALIFIED — ``None`` for a
    cgroup whose reading does not govern. That question has exactly one owner,
    :attr:`~teatree.utils.ram_scope.RamHeadroom.cgroup_is_box_scoped`, surfaced as
    ``box_watermark_cap_gb``; every caller passes it through that. Closing this band at a
    LOWER end instead would restate the scope test's floor here, and that floor is
    operator-overridable (``FACTORY_WORKER_MEMORY_FLOOR_GIB``) — a lowered override makes
    a small cap box-scoped and permanently braked while a restated default silently
    declines to name it.
    """
    if cap_gb is None or cap_gb > RAM_RESUME_FLOOR_GB:
        return None
    return (
        f"impossible admission ceiling: the cgroup memory cap is {cap_gb:.3g} GiB but a braked "
        f"governor only re-admits above RAM_RESUME_FLOOR_GB={RAM_RESUME_FLOOR_GB:.0f} GiB, so once "
        "braked this lane can NEVER resume. Raise the container mem_limit above the resume floor "
        "(or lower the floor)."
    )


def admission_pressure(
    *,
    quota: QuotaSignal,
    metered: "MeteredSignal | None" = None,
    shed_at: float = ADMISSION_PRESSURE_SHED_AT,
) -> AdmissionPressure:
    """Fold every readable dimension into one scalar, each normalised to its own watermark.

    *metered* is the metered lane's own park state, the subscription quota's counterpart. The
    two are mutually exclusive by lane selection at the caller, so a dispatch is judged
    against the budget it would actually spend rather than against both.

    An unreadable dimension contributes NO component rather than a zero, so it can
    neither raise the pressure nor be mistaken for a healthy reading — a stale quota
    cache is the steady state here, not an exception.
    """
    components: list[PressureComponent] = []
    if quota.fresh:
        components.extend(_quota_components(quota))
    if metered is not None and metered.fresh:
        components.extend(_metered_components(metered))
    return AdmissionPressure(components=tuple(components), shed_at=shed_at)


def _quota_components(quota: QuotaSignal) -> list[PressureComponent]:
    pace = weekly_pace(quota)
    return [
        PressureComponent(
            name="accounts-exhausted",
            value=1.0 if quota.all_accounts_exhausted else 0.0,
            detail="every account is quota-exhausted — retrying into a rate limit is pure burn",
        ),
        PressureComponent(
            name="weekly-quota",
            value=_clamp(quota.weekly_utilization / WEEKLY_WINDOW_BRAKE),
            detail=f"weekly window spent ({quota.weekly_utilization:.0%}) — no budget left to admit against",
        ),
        PressureComponent(
            name="5h-quota",
            value=_clamp(quota.short_utilization / SHORT_WINDOW_BRAKE),
            detail=f"5h window spent ({quota.short_utilization:.0%}) — a hard rate limit is imminent",
        ),
        PressureComponent(
            name="weekly-pace",
            value=_clamp((1.0 - pace) / (1.0 - PACE_DENY)),
            detail=f"weekly burn outruns the reset (pace {pace:.2f}) — pacing to the window",
        ),
    ]


def _metered_components(metered: MeteredSignal) -> list[PressureComponent]:
    return [
        PressureComponent(name="metered-lane-parked", value=1.0 if metered.parked else 0.0, detail=metered.park_detail)
    ]


def _clamp(value: float) -> float:
    """Floor at zero only: an over-1.0 reading is a louder HALT and stays legible as one."""
    return max(0.0, value)


__all__ = [
    "ADMISSION_PRESSURE_SHED_AT",
    "DEGRADE_AT",
    "HALT_AT",
    "PACE_DENY",
    "RAM_BRAKE_FLOOR_GB",
    "RAM_RESUME_FLOOR_GB",
    "SHORT_WINDOW_BRAKE",
    "UNREAD_QUOTA",
    "WEEKLY_WINDOW_BRAKE",
    "WEEKLY_WINDOW_SECONDS",
    "AdmissionPressure",
    "MachineSignal",
    "MeteredSignal",
    "PressureBand",
    "PressureComponent",
    "QuotaSignal",
    "admission_pressure",
    "resume_ceiling_conflict",
    "weekly_pace",
]

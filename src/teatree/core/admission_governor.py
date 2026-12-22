"""The adaptive admission governor — one chokepoint every dispatcher asks.

Every dispatcher consults this decision BEFORE admitting work. Static concurrency
settings become CEILINGS, not targets.

**Token budget is the PRIMARY signal; machine pressure is secondary.** The budget that
actually runs out is the model quota, on a WEEKLY window — a box with idle CPU and no
weekly quota must admit nothing. Machine load is a second, independent brake.

The probe is deterministic and model-free: cached per-account rate-limit rows, the load
average, the core count, and terminal task counts. Nothing here consults a model, so it
is safe to ask at every admission decision — which is the point, admission is naturally
EVENT-DRIVEN. A polling timer is only a safety net, never the mechanism.

Refusals are visible by construction: every :class:`AdmissionDecision` carries a
``reason``, and the loop-side caller logs it. A governor that refuses silently
can hide a dead loop.

**Which signals are whole-box, and which are lane-local.** Load and memory are
whole-box: an orchestrating session's harness sub-agents never claim a ``Task``, so they
are invisible to every count the factory keeps, but they consume the same cores. Counts
— ``claimed_agent_count``, the intake in-flight budget — are lane-local by construction
and named so at each call site. The deliberate split is that foreign occupancy BRAKES the
producer and only REPORTS on the rest: the admission-pressure scalar bounds intake, because
slowing the producer cannot deadlock a factory whose review and ship lanes still drain the
pile, while the agent lanes keep only the binary watermark brake below — scaling their
measured capacity by the same headroom would,
at the shipped factor, leave a 4-core box ONE expensive slot and starve the drain.

**The brakes are ONE scalar, not six ``if``s.** Every watermark below normalises to
``1.0`` in :mod:`teatree.core.admission_pressure`, so :func:`decide_admission` refuses on
a single :data:`~teatree.core.admission_pressure.PressureBand.HALT` verdict — and the
range beneath it is what the cheap/expensive shed and the intake term read. The signal
dataclasses live there for the same reason: they are the scalar's inputs, so the
dependency runs this way only.

The governor applies on every admission path.
"""

import datetime as dt
import logging
import math
from dataclasses import dataclass

from teatree.core.admission import machine_load
from teatree.core.admission.measured_runtime import recorded_count, recorded_peril
from teatree.core.admission.metered_park import read_metered_signal
from teatree.core.admission.runtime_hooks import hooks
from teatree.core.admission.write_ceiling import budget_capacity
from teatree.core.admission_pressure import (
    MEASURED_HOST_CAUSE,
    RAM_BRAKE_FLOOR_GB,
    RAM_RESUME_FLOOR_GB,
    UNREAD_QUOTA,
    YIELD_COLLAPSE_CAUSE,
    AdmissionDecision,
    AdmissionPressure,
    MachineSignal,
    MeteredSignal,
    PressureBand,
    QuotaSignal,
    admission_pressure,
    resume_ceiling_conflict,
    weekly_pace,
)
from teatree.quality.pytest_resource_contract import TOTAL_TEST_WORKERS_PER_CORE

logger = logging.getLogger(__name__)

#: Yield-per-token: high burn producing nothing is the waste that matters. Below this
#: completion ratio the marginal token buys zero, so the governor STOPS admitting rather
#: than throttling slightly. Fewer than ``YIELD_MIN_SAMPLES`` terminal tasks is unknown,
#: and unknown never brakes.
YIELD_COLLAPSE_RATIO = 0.2
YIELD_MIN_SAMPLES = 5

#: Open unmerged PRs above which a zero-merge window is inventory pile-up rather than a
#: quiet day. Below it "nothing merged" is unremarkable and must never brake.
MERGE_STALL_MIN_OPEN_PRS = 3

#: Consecutive merge-sweep refusals before a PR counts as STUCK rather than merely
#: waiting. Matches the aged-skip surfacing threshold, so the two agree on the word.
MERGE_STUCK_AFTER_TICKS = 3


@dataclass(frozen=True)
class YieldSignal:
    """Terminal task outcomes over the recent window — merged work per token spent."""

    completed: int
    failed: int

    @property
    def samples(self) -> int:
        return self.completed + self.failed

    @property
    def collapsed(self) -> bool:
        if self.samples < YIELD_MIN_SAMPLES:
            return False
        return self.completed / self.samples < YIELD_COLLAPSE_RATIO


@dataclass(frozen=True)
class SupplementalAdmissionSignals:
    """Optional budget and outcome signals supplied by the admitting lane."""

    metered: MeteredSignal | None = None
    yield_signal: YieldSignal | None = None


_NO_SUPPLEMENTAL_SIGNALS = SupplementalAdmissionSignals()


@dataclass(frozen=True)
class MergeSignal:
    """Merge throughput — whether produced work is actually LANDING.

    :class:`YieldSignal` asks "did tasks finish?", and a task that finished by opening a
    PR nothing can merge answers yes. This asks what that cannot: did anything merge? A
    factory whose tasks all complete while its PRs pile up is producing inventory, and
    each further coding admission deepens the pile without making any of it likelier to
    land, while every loop reads green.

    Consumed by the ISSUE-INTAKE gate, not by :func:`decide_admission`: it must stop new
    work being started without touching the ship and review lanes that drain the pile,
    and intake is the only decision point where that distinction exists.

    ``fresh`` is False when the rows could not be read. Unknown never brakes, the same
    rule :func:`read_quota_signal` follows and for the same reason: a probe that cannot
    answer must not be able to halt the factory.
    """

    fresh: bool
    open_prs: int
    stuck_prs: int
    stuck_refs: tuple[str, ...] = ()

    @property
    def stalled(self) -> bool:
        """Every open PR is one the sweep keeps refusing — nothing can land at all."""
        if not self.fresh:
            return False
        return self.open_prs >= MERGE_STALL_MIN_OPEN_PRS and self.stuck_prs >= self.open_prs


#: Measured p90 pytest-xdist worker RSS from the kernel OOM log: a measurement, never a setting.
MEASURED_TEST_WORKER_GB = 1.25


def per_agent_test_workers(*, cores: int, active_agents: int, ram_available_gb: float | None = None) -> int:
    """Per-agent pytest worker request; the shared pool enforces the box total.

    Exported to a child agent as ``PYTEST_XDIST_AUTO_NUM_WORKERS`` (clamped to
    ``LOCAL_MAX_TEST_WORKERS``), which is how pytest-xdist resolves ``-n auto``. Every
    run takes slots from the shared pool before workers start.

    *ram_available_gb* is the live cgroup-aware reading, divided by the measured
    worker size :data:`MEASURED_TEST_WORKER_GB`; no configured number enters. The
    smaller of the CPU and memory totals wins. Both constrain the total before it is
    divided among agents.

    An unread reading is the fail-safe path, and it is BOUNDED rather than closed: the
    result is exactly the cores-derived bound, never a manufactured clamp to 1. Denying
    on an unreadable ``/proc`` file is a kill switch operated by a missing file.

    The share floors at 1 (an agent with zero test workers cannot run its suite).
    At high agent counts these requests can sum past the total, so the shared pool
    arbitrates the actual workers.
    """
    total = max(1, int(cores)) * TOTAL_TEST_WORKERS_PER_CORE
    if ram_available_gb is not None:
        budget = math.floor(max(0.0, ram_available_gb - RAM_BRAKE_FLOOR_GB) / MEASURED_TEST_WORKER_GB)
        total = min(total, budget)
    return max(1, total // max(1, int(active_agents)))


def pressure_for(*, quota: QuotaSignal, metered: MeteredSignal | None = None) -> AdmissionPressure:
    """The live scalar for these signals.

    The ONE seam every consumer of the band reads, so the threshold is resolved in one
    place and a lane cannot end up judging its own band against a different one. The
    pure arithmetic stays config-free in :mod:`teatree.core.admission_pressure`; this
    wrapper is only the config half.

    Standing the token brakes down needs no parameter: an unread quota already contributes
    nothing, so the switch is spent HERE — in the config half that owns it — rather than
    widening the pure fold with a flag only this caller would ever pass. The ceiling is
    derived from the REAL quota in :func:`decide_admission` before this is reached, so
    standing the brake down refuses less without ever buying more concurrency.
    """
    if not hooks.token_brakes_apply():
        quota, metered = UNREAD_QUOTA, None
    return admission_pressure(quota=quota, metered=metered)


def decide_admission(
    *,
    quota: QuotaSignal,
    machine: MachineSignal,
    signals: SupplementalAdmissionSignals = _NO_SUPPLEMENTAL_SIGNALS,
) -> AdmissionDecision:
    """Apply quota and yield policy to the fresh measured host count.

    CPU, RAM, paging and disk peril belong to the measured controller, so the machine signal is not read here.
    """
    del machine
    # The recorded peril first: no probe that can fail may run before it and turn a failure into an admit.
    in_peril = recorded_peril() is not None
    ceiling = 0 if in_peril else budget_capacity(quota, recorded_count()).value
    if ceiling == 0:
        return AdmissionDecision(
            admit=False,
            reason="measured admission holds (peril or metrics-unavailable)",
            ceiling=0,
            braked=True,
            cause=MEASURED_HOST_CAUSE,
        )
    pressure = pressure_for(quota=quota, metered=signals.metered)
    if pressure.band is PressureBand.HALT:
        cause = pressure.dominant.name if pressure.dominant is not None else ""
        return AdmissionDecision(admit=False, reason=pressure.reason, ceiling=ceiling, braked=True, cause=cause)

    if signals.yield_signal is not None and signals.yield_signal.collapsed:
        yield_signal = signals.yield_signal
        reason = (
            f"yield collapsed ({yield_signal.completed}/{yield_signal.samples} terminal tasks completed) — "
            "the marginal token is buying zero"
        )
        # Not a machine brake: persisting it would hold the load and RAM watermarks at their resume floors.
        return AdmissionDecision(admit=False, reason=reason, ceiling=ceiling, braked=False, cause=YIELD_COLLAPSE_CAUSE)

    return AdmissionDecision(
        admit=True, reason=f"admitting up to {ceiling} — signals healthy", ceiling=ceiling, braked=False
    )


def resume_agent_ceiling(machine: MachineSignal) -> int:
    """Resume uses the same fresh measured count as dispatch and intake; nothing resumes in peril."""
    del machine
    return 0 if recorded_peril() is not None else recorded_count()


def resume_shed_directive(*, restored: int, machine: MachineSignal) -> str:
    """The shed instruction for an over-ceiling restore, or ``""`` when the fleet fits.

    Empty at or under the ceiling, so a resume on an idle host is unchanged. Over it the
    string names the restored count AND the live ceiling that count is being judged against —
    a refusal that does not say what it measured is the silent-brake failure the rest of this
    module exists to avoid.
    """
    ceiling = resume_agent_ceiling(machine)
    if restored <= ceiling:
        return ""
    return (
        f"ADMISSION — RESTORED FLEET OVER CEILING. This resume brought back {restored} background "
        f"agents; the live machine carries {ceiling} (load {machine.load1:.0f} on {machine.load_scope_cores} "
        "cores). The ramp that paced this fleet belonged to the dispatch, not the agents, so the "
        "restore replayed it in one step. Shed down to the ceiling — stop or collect the surplus "
        "agents — BEFORE dispatching anything new."
    )


def read_merge_signal(*, overlay: str = "", stuck_after: int = MERGE_STUCK_AFTER_TICKS) -> MergeSignal:
    """Open PRs, and how many of them the merge sweep keeps refusing.

    Scoped to *overlay* because the gate it feeds is per-overlay: counting globally lets a
    stall in one overlay brake intake in another, which is a silent cross-tenant brake that
    a single-overlay box can never show.

    A streak only counts when it names a PR that is STILL LIVE. ``SweepSkipStreak.resolve``
    fires only on a live ``pr_sweep.*`` signal for that exact ``(slug, pr_id)``, so a PR that
    merged or closed outside the sweep leaves its row behind forever. Counting rows
    independently of the live set lets those fossils outnumber real PRs and brake a pipeline
    in which every open PR is healthy.

    Both slugs are folded to lower case before they are compared, the repo-wide rule
    :meth:`~teatree.core.models.pull_request.PullRequestQuerySet.for_pr` states: a forge slug
    is case-insensitive, so a streak recorded as ``Owner/Repo`` names the very PR the live
    set holds as ``owner/repo``. Matching exactly drops every such streak, ``stuck_prs``
    undercounts and the brake never fires — failing toward MORE claiming, the one direction
    this gate exists to prevent.

    Both sides are then counted over that ONE de-duplicated key space. ``SweepSkipStreak``
    is unique on ``(slug, pr_id)`` case-SENSITIVELY, so ``Owner/Repo``#800 and
    ``owner/repo``#800 are two legal rows naming one PR: counting rows against a live set
    counted by key lets that PR contribute 2 to ``stuck_prs`` and 1 to ``open_prs``, and
    enough such pairs push ``stuck_prs >= open_prs`` while healthy PRs are still moving —
    a brake fired on arithmetic, which is the silent stall this gate exists to catch.

    A read that raises returns ``fresh=False`` — unknown never brakes, because a probe that
    cannot answer must not be able to halt the factory.
    """
    from teatree.core.models import PullRequest, SweepSkipStreak

    try:
        live = PullRequest.objects.live()
        # Keep the CI-verdict flap in the surfacing streak, but do not turn an
        # indeterminate forge lookup into proof that a PR is stuck. A few such transient
        # lookups across a small board would halt all intake.
        streaks = SweepSkipStreak.objects.aged(threshold=stuck_after).exclude(reason="required_checks_indeterminate")
        if overlay:
            live = live.filter(overlay=overlay)
            streaks = streaks.filter(overlay=overlay)
        live_keys = {
            (str(repo).lower(), int(iid)) for repo, iid in live.values_list("repo", "iid") if str(iid).isdigit()
        }
        streak_keys = {(str(slug).lower(), int(pr_id)) for slug, pr_id in streaks.values_list("slug", "pr_id")}
        stuck_keys = sorted(streak_keys & live_keys)
    except Exception:
        logger.exception("merge-throughput probe failed — reporting unknown, which never brakes")
        return MergeSignal(fresh=False, open_prs=0, stuck_prs=0)
    return MergeSignal(
        fresh=True,
        open_prs=len(live_keys),
        stuck_prs=len(stuck_keys),
        stuck_refs=tuple(f"{repo}#{iid}" for repo, iid in stuck_keys),
    )


def read_machine_signal(*, ram_available_gb: float | None = None) -> MachineSignal:
    """Read host or container pressure."""
    return machine_load.read_machine_signal(ram_available_gb=ram_available_gb)


def read_quota_signal(now: dt.datetime | None = None) -> QuotaSignal:
    if hooks.quota_signal is None:
        message = "quota signal requested before the app registry is ready"
        raise RuntimeError(message)
    return hooks.quota_signal(now)


#: Re-exported from :mod:`teatree.core.admission_pressure`, which owns the signals and the
#: watermarks they normalise against: this stays the one import site every caller already
#: uses, so no consumer moved.
__all__ = [
    "MEASURED_TEST_WORKER_GB",
    "RAM_BRAKE_FLOOR_GB",
    "RAM_RESUME_FLOOR_GB",
    "AdmissionDecision",
    "AdmissionPressure",
    "MachineSignal",
    "MeteredSignal",
    "PressureBand",
    "QuotaSignal",
    "YieldSignal",
    "decide_admission",
    "per_agent_test_workers",
    "pressure_for",
    "read_machine_signal",
    "read_metered_signal",
    "read_quota_signal",
    "resume_agent_ceiling",
    "resume_ceiling_conflict",
    "resume_shed_directive",
    "weekly_pace",
]

import logging
import os
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import TYPE_CHECKING

from django.utils import timezone

from teatree.core.admission.dispatch_lane import configured_dispatch_lane
from teatree.core.admission.headless_status import HeadlessAdmissionJson, admission_line
from teatree.core.admission.hold import AdmissionHold, claim_block_hold, guard_hold
from teatree.core.admission.lanes import LaneBound, LaneOccupancy
from teatree.core.admission.measured_admission import Decision, capacity_danger
from teatree.core.admission.measured_runtime import read_capacity, recorded_bound, recorded_peril, run_places
from teatree.core.admission.runtime_hooks import hooks
from teatree.core.admission.write_ceiling import budget_capacity
from teatree.core.admission_governor import AdmissionDecision, pressure_for, read_metered_signal, read_quota_signal
from teatree.core.admission_hooks import admission_unmeasured
from teatree.core.admission_pressure import (
    MEASURED_HOST_CAUSE,
    UNREAD_QUOTA,
    AdmissionPressure,
    MeteredSignal,
    QuotaSignal,
)
from teatree.core.admission_priority import ADMISSION_ORDER_TEXT
from teatree.core.factory.start_denial import start_denial
from teatree.core.managers_admission import (
    LoopPlace,
    RunPlaces,
    RunPoolOccupancy,
    SeatedApart,
    _task_model,
    coordinating_asker_is_admin,
    in_loop_lane,
    record_measured_admission,
    seated_pending_rows,
)
from teatree.core.managers_task_claim import claim_admission_block_reason
from teatree.core.modelkit.loop_runs import periodic_loop_kind
from teatree.core.modelkit.phases import CheapClass, PhaseCost, is_coordinating, phase_cost
from teatree.core.modelkit.task_status import TaskStatus
from teatree.core.models.task_attempt import TaskAttempt
from teatree.core.telemetry.admission import record_admission_decision
from teatree.request_cache import request_scope
from teatree.utils.throttled_log import digitless, warn_throttled

if TYPE_CHECKING:
    from teatree.core.managers_task_claim import ClaimCandidate

logger = logging.getLogger(__name__)


def unmeasured_refusal(error: BaseException) -> str:
    return f"admission unmeasured (probe raised {type(error).__name__})"


def _no_danger() -> str | None:
    return None


@dataclass
class AgentAdmission:
    """One measured probe held across a drain; all phases share durable booking."""

    expensive_denied: str | None
    review_denied: str | None
    retiring_denied: str | None
    cheap_denied: str | None
    answering_denied: str | None = None
    architectural_review_denied: str | None = None
    maintenance_denied: str | None = None
    cheap_lane: LaneBound = field(default_factory=LaneBound)
    architectural_review_lane: LaneBound = field(default_factory=LaneBound)
    maintenance_lane: LaneBound = field(default_factory=LaneBound)
    review_lane: LaneBound = field(default_factory=LaneBound)
    retiring_lane: LaneBound = field(default_factory=LaneBound)
    expensive_lane: LaneBound = field(default_factory=LaneBound)
    answering_lane: LaneBound = field(default_factory=LaneBound)
    expensive_guard_denied: str | None = None
    cheap_guard_denied: str | None = None
    guard_hold: AdmissionHold | None = None
    coordinating_guard_denied: str | None = None
    coordinating_guard_hold: AdmissionHold | None = None
    architectural_review_guard_denied: str | None = None
    maintenance_guard_denied: str | None = None
    loop_capacity_denied: str | None = None
    read_loop_danger: Callable[[], str | None] = _no_danger
    seats_released: int = 0
    shared: LaneBound | None = None
    places: RunPlaces | None = None
    measured_reason: str = ""
    #: Where the shared bound came from and which process computed it, so a real limit of 1 reads as one.
    bound_source: str = ""
    #: The verdict for work on a person's own pool, unpaced by the instance quota; ``None`` while that quota holds none.
    own_pool: "AgentAdmission | None" = None
    _unmeasured: str | None = None

    @classmethod
    def unmeasured(cls, error: BaseException) -> "AgentAdmission":
        refusal = unmeasured_refusal(error)
        return cls(
            expensive_denied=refusal,
            review_denied=refusal,
            retiring_denied=refusal,
            cheap_denied=refusal,
            answering_denied=refusal,
            architectural_review_denied=refusal,
            maintenance_denied=refusal,
            expensive_guard_denied=refusal,
            cheap_guard_denied=refusal,
            coordinating_guard_denied=refusal,
            architectural_review_guard_denied=refusal,
            maintenance_guard_denied=refusal,
            guard_hold=AdmissionHold.UNREADABLE,
            coordinating_guard_hold=AdmissionHold.UNREADABLE,
        )

    def pool_verdict(self, task: "ClaimCandidate") -> "AgentAdmission":
        """The verdict *task* meets when booked or claimed: the instance quota holds no work on a person's own pool."""
        if self.own_pool is None or hooks.instance_credentials_hold(task):
            return self
        return self.own_pool

    def _limits(self, cost: PhaseCost | CheapClass) -> tuple[LaneBound, str | None]:
        return {
            PhaseCost.EXPENSIVE: (self.expensive_lane, self.expensive_denied),
            PhaseCost.ANSWERING: (self.answering_lane, self.answering_denied),
            PhaseCost.ARCHITECTURAL_REVIEW: (self.architectural_review_lane, self.architectural_review_denied),
            PhaseCost.MAINTENANCE: (self.maintenance_lane, self.maintenance_denied),
            PhaseCost.CHEAP: (self.cheap_lane, self.cheap_denied),
            CheapClass.RETIRING: (self.retiring_lane, self.retiring_denied),
            CheapClass.REVIEW: (self.review_lane, self.review_denied),
        }[cost]

    def denied_for(self, cost: PhaseCost, *, cheap_class: CheapClass | None = None) -> str | None:
        """The reason to refuse one more admission of *cost*, or ``None`` to admit."""
        if self.shared is not None and self.shared.spent():
            bound = f"{self.shared.ceiling}: {self.bound_source}" if self.bound_source else str(self.shared.ceiling)
            return f"measured occupancy bound reached ({bound}); {self.measured_reason}"
        for kind in (cost, cheap_class if cost is PhaseCost.CHEAP else None):
            if kind is None:
                continue
            lane, denied = self._limits(kind)
            if denied is not None:
                return denied
            if lane.spent():
                return f"{kind} headroom spent this pass ({lane.admitted} admitted, lane ceiling reached)"
        return None

    def denied_reason(self, phase: str = "", *, task_pk: int | None = None) -> str | None:
        """Check the applicable brakes. A review needs the task ID to identify a loop-created row."""
        if is_coordinating(phase):
            return self.coordinating_guard_denied
        if in_loop_lane(phase, task_pk):
            return self.loop_denial(phase)
        return self.denied_for(phase_cost(phase), cheap_class=CheapClass.of(phase))

    def loop_denial(self, phase: str = "") -> str | None:
        """The guards and the danger lines as this verdict read them, apart from the work and review places."""
        return self.claim_denied_reason(phase, seated=True) or self.loop_capacity_denied

    def coordinating_denied(self, task_pk: int) -> str | None:
        """The guard a coordinating row meets: an admin's passes an overloaded host, any other asker's does not."""
        return self.coordinating_guard_denied if coordinating_asker_is_admin(task_pk) else self.cheap_guard_denied

    def claim_denied_reason(self, phase: str, *, seated: bool, task_pk: int | None = None) -> str | None:
        """A seated row has paid for its lane; independent brakes can still refuse its claim."""
        if not seated:
            return self.denied_reason(phase, task_pk=task_pk)
        if is_coordinating(phase):
            return self.coordinating_guard_denied
        if task_pk is not None and in_loop_lane(phase, task_pk):
            return self.loop_denial(phase)
        if task_pk is not None and self.places is not None and self.places.total is None:
            pool = self.places.admission_pool(self.places.available())
            if not pool.can_claim(task_pk, timezone.now()):
                return "measured seat unavailable or reserved for expedited work"
        return self._claim_guard(phase_cost(phase))

    def _claim_guard(self, cost: PhaseCost) -> str | None:
        if cost is PhaseCost.ARCHITECTURAL_REVIEW:
            return self.architectural_review_guard_denied
        if cost is PhaseCost.MAINTENANCE:
            return self.maintenance_guard_denied
        return (
            self.cheap_guard_denied if cost in {PhaseCost.CHEAP, PhaseCost.ANSWERING} else self.expensive_guard_denied
        )

    def refusal_of_every_lane(self) -> str | None:
        """The expensive lane's ceiling reason when every lane is full and no guard brake is on, else ``None``."""
        if self.expensive_guard_denied or self.cheap_guard_denied:
            return None
        denials = (
            self.expensive_denied,
            self.review_denied,
            self.retiring_denied,
            self.answering_denied,
            self.architectural_review_denied,
            self.maintenance_denied,
        )
        return denials[0] if all(denials) else None

    def admit(self, task_pk: int, phase: str, *, at: str) -> bool:
        """Book before dispatch so the next probe sees the admission even if the worker has yet to start.

        A failed dispatch holds its place for at most ADMITTED_INFLIGHT_WINDOW.
        """
        loop = in_loop_lane(phase, task_pk)
        if loop:
            refusal = self.loop_denial(phase)
        else:
            refusal = self.coordinating_denied(task_pk) if is_coordinating(phase) else self.denied_reason(phase)
        denied = refusal or self._book(task_pk, phase, loop=loop)
        if denied is None:
            return True
        TaskAttempt.objects.record_admission_hold(task_pk, denied)
        lane = _lane_label(phase, loop=loop)
        _announce_denial(lane, denied, "Governor DENIED %s of task %s: %s (staying PENDING)", at, task_pk, denied)
        return False

    def _latest_loop_danger(self) -> str | None:
        """Check danger again mid-burst. One unreadable probe holds the rest of the pass."""
        if self._unmeasured is not None:
            return self._unmeasured
        try:
            return self.read_loop_danger()
        except Exception as error:
            self._unmeasured = unmeasured_refusal(error)
            logger.warning("loop lane danger lines unreadable; refusing the pass", exc_info=True)
            admission_unmeasured("headless", error=error)
            return self._unmeasured

    @staticmethod
    def _loop_unavailable(phase: str) -> str:
        if kind := periodic_loop_kind(phase):
            return f"the {kind} loop place is unavailable or a peril was recorded"
        return "already dispatched this window, or a peril was recorded since this verdict"

    def _book(self, task_pk: int, phase: str, *, loop: bool) -> str | None:
        """Book both the lane-total and class bounds in the conditional write."""
        if loop and (danger := self._latest_loop_danger()) is not None:
            return danger
        if loop:
            return None if LoopPlace.book(_task_model().objects.all(), task_pk) else self._loop_unavailable(phase)
        if self.shared is not None:
            coordinating = is_coordinating(phase)
            ceiling = self.shared.ceiling
            if not record_measured_admission(
                _task_model().objects.all(), task_pk, ceiling or 0, coordinating=coordinating, places=self.places
            ):
                if coordinating:
                    return "no coordinating seat: this conversation is being answered, or every seat is taken"
                where = f"the agent run pool ({ceiling} places)"
                return f"measured seat unavailable ({ceiling}) in {where}; {self.measured_reason}"
            if not coordinating:
                self.shared.admitted += 1
            return None
        return self._book_by_class(task_pk, phase)

    def _book_by_class(self, task_pk: int, phase: str) -> str | None:
        cost = phase_cost(phase)
        cheap_class = CheapClass.of(phase)
        lane, _ = self._limits(cheap_class or cost)
        total_lane = self.cheap_lane if cheap_class is not None else lane
        if not _task_model().objects.record_admission(
            task_pk,
            cheap_class=cheap_class,
            lane=cost,
            lane_ceiling=total_lane.ceiling,
            class_ceiling=lane.ceiling if cheap_class is not None else None,
        ):
            if total_lane.ceiling is None:
                return "already dispatched this window"
            return f"no {cheap_class or cost}-phase seat: already dispatched this window, or a racer took the last one"
        if cheap_class is not None:
            total_lane.admitted += 1
        lane.admitted += 1
        return None

    def reconciled(self) -> "AgentAdmission":
        if (
            self.places is not None
            and not self.cheap_guard_denied
            and self.places.release_excess_pending(timezone.now())
        ):
            return agent_admission_verdict()
        return self

    def log_denials(self) -> None:
        """Share the throttle key with admission so repeated refusals are reported once per lane."""
        for cost in PhaseCost:
            if cost is PhaseCost.ARCHITECTURAL_REVIEW and self.shared is not None:
                continue
            classes = tuple(CheapClass) if cost is PhaseCost.CHEAP and self.cheap_denied is None else (None,)
            for cheap_class in classes:
                denied = self.denied_for(cost, cheap_class=cheap_class)
                if denied is not None:
                    _announce_denial(
                        str(cheap_class or cost),
                        denied,
                        "Governor DENIED headless admission of %s work: %s (rows stay queued)",
                        cheap_class or cost,
                        denied,
                    )
        if self.seats_released:
            warn_throttled(
                logger,
                "admission-seats-released",
                "Cheap lanes released %s unclaimed seat(s) — the runner backlog outran the seat window, "
                "so the ceiling is soft until it drains",
                self.seats_released,
            )


_NO_PRESSURE = AdmissionPressure(components=())


def _lane_label(phase: str, *, loop: bool) -> str:
    if loop:
        return "loop"
    return "coordinating" if is_coordinating(phase) else str(CheapClass.of(phase) or phase_cost(phase))


def _announce_denial(lane: str, reason: str, message: str, *args: object) -> None:
    warn_throttled(logger, f"admission-denied:{lane}:{digitless(reason)}", message, *args)


def _lane_budget() -> tuple[QuotaSignal, MeteredSignal]:
    if configured_dispatch_lane() == TaskAttempt.Lane.METERED or hooks.runs_are_paid():
        return UNREAD_QUOTA, read_metered_signal()
    return read_quota_signal(), MeteredSignal(fresh=False)


def claim_run_places() -> RunPlaces | None:
    """Check the same budget brakes at lease time without repeating a capacity probe."""
    quota, metered = _lane_budget()
    pressure = pressure_for(quota=quota, metered=metered)
    if pressure.value >= 1:
        return None
    return RunPlaces(
        cheap_only=pressure.value >= pressure.shed_at, budget=budget_capacity(quota, recorded_bound()).value
    )


def deterministic_claim_available(task: "ClaimCandidate") -> bool:
    places = claim_run_places()
    if places is None:
        return False
    if in_loop_lane(task.phase, task.pk):
        return recorded_peril() is None and (
            not places.cheap_only or phase_cost(task.phase) in {PhaseCost.CHEAP, PhaseCost.ANSWERING}
        )
    return places.admission_pool(places.available()).can_claim(task.pk, timezone.now())


@dataclass(frozen=True)
class HeadlessAdmissionStatus:
    capacity: Decision
    pressure: AdmissionPressure
    occupied: LaneOccupancy
    places: RunPlaces | None = None
    seats_released: int = 0
    blocked: str = ""
    blocked_by: AdmissionHold = AdmissionHold.PAUSED
    pools: RunPoolOccupancy = field(default_factory=RunPoolOccupancy)
    #: The measured count before the instance quota's weekly pace narrows it.
    unpaced: Decision | None = None

    def verdict(self) -> AgentAdmission:
        instance = self._verdict()
        unpaced = self.unpaced or self.capacity
        if self.pressure.value >= self.pressure.shed_at or unpaced.count > self.capacity.count:
            own = replace(self, capacity=unpaced, pressure=_NO_PRESSURE, unpaced=None).verdict()
            instance.own_pool = own if unpaced.count > self.capacity.count else replace(own, shared=instance.shared)
        return instance

    def _verdict(self) -> AgentAdmission:
        capacity = self.capacity
        # Saturation and missing metrics already reduce the measured count. Peril stops new work.
        physical = (
            f"{capacity.reason}; {self.line()}" if capacity.hold and capacity.reason.startswith("peril") else None
        )
        token = self.pressure.reason if self.pressure.value >= 1 else None
        expensive = self.pressure.reason if self.pressure.value >= self.pressure.shed_at else None
        guard = self.blocked or physical or token
        denial = guard or self._seats_taken()
        return AgentAdmission(
            expensive_denied=guard or expensive or denial,
            cheap_denied=denial,
            review_denied=denial,
            retiring_denied=denial,
            answering_denied=denial,
            architectural_review_denied=guard or expensive or denial,
            maintenance_denied=guard or expensive or denial,
            expensive_guard_denied=guard or expensive,
            cheap_guard_denied=guard,
            guard_hold=guard_hold(
                blocked=self.blocked_by if self.blocked else None, peril=bool(physical), tokens=bool(token)
            ),
            coordinating_guard_denied=self.blocked or token,
            coordinating_guard_hold=guard_hold(
                blocked=self.blocked_by if self.blocked else None, peril=False, tokens=bool(token)
            ),
            architectural_review_guard_denied=guard or expensive,
            maintenance_guard_denied=guard or expensive,
            loop_capacity_denied=capacity_danger(capacity.inputs),
            read_loop_danger=self._loop_danger,
            shared=LaneBound.from_width(self._task_count(), self.occupied.shared),
            places=replace(self.places or RunPlaces(), cheap_only=bool(expensive)),
            measured_reason=self.line(),
            bound_source=f"{capacity.reason}, decided by process {os.getpid()}",
        )

    def _loop_danger(self) -> str | None:
        return capacity_danger(read_capacity(self.occupied.shared).inputs)

    def _task_count(self) -> int:
        return (self.places or RunPlaces()).task_count(self.capacity.count)

    def _seats_taken(self) -> str | None:
        capacity = self.capacity
        if self.occupied.shared < self._task_count():
            return None
        return f"measured occupancy {self.occupied.shared} at/over bound {self._task_count()}; {capacity.reason}"

    def recorded_refusal(self) -> str:
        """The refusal in the ledger's fixed words; the measured line and the block text stay in the log."""
        capacity = self.capacity
        if taken := self._seats_taken():
            return taken
        if self.blocked:
            return f"claims held: {self.blocked_by}"
        if capacity.hold and capacity.reason.startswith("peril"):
            return capacity.reason
        return self.pressure.reason

    def line(self) -> str:
        return admission_line(self.as_json())

    def _expedited_seats(self) -> int:
        pool = (self.places or RunPlaces()).admission_pool(self.capacity.count)
        return pool.ceiling - pool.ordinary

    def as_json(self) -> HeadlessAdmissionJson:
        return HeadlessAdmissionJson(
            ceiling=self.capacity.count,
            bound=self.capacity.bound,
            reason=self.blocked or self.capacity.reason,
            occupied=self.occupied.shared,
            work_occupied=self.pools.work_occupied,
            loop_occupied=self.pools.loop_occupied,
            loop_places=self.pools.loop_places,
            coordinator_occupied=self.pools.coordinator_occupied,
            coordinator_places=self.pools.coordinator_places,
            inputs=self.capacity.inputs,
            token_pressure=self.pressure.value,
            token_reason=self.pressure.reason,
            rank=ADMISSION_ORDER_TEXT,
            reserved_seats=self._expedited_seats(),
            holding=self.blocked
            or (
                self.capacity.reason
                if self.capacity.hold
                else self.pressure.reason
                if self.pressure.value >= self.pressure.shed_at
                else ""
            ),
        )


def read_run_pools(now: datetime, *, active_leases: frozenset[str] | None = None) -> RunPoolOccupancy:
    return SeatedApart.occupancy(now, active_leases=active_leases)


def _read_admission(*, blocked: str = "", blocked_by: AdmissionHold = AdmissionHold.PAUSED) -> HeadlessAdmissionStatus:
    model = _task_model()
    quota, metered = _lane_budget()
    pools = read_run_pools(timezone.now())
    occupied = LaneOccupancy(
        expensive=model.objects.expensive_lane_occupancy(),
        review=model.objects.cheap_class_occupancy(CheapClass.REVIEW),
        retiring=model.objects.cheap_class_occupancy(CheapClass.RETIRING),
        answering=model.objects.lane_occupancy(PhaseCost.ANSWERING),
        architectural_review=model.objects.lane_occupancy(PhaseCost.ARCHITECTURAL_REVIEW),
        maintenance=model.objects.lane_occupancy(PhaseCost.MAINTENANCE),
        loop=pools.loop,
        coordinating=pools.coordinating,
    )
    measured = read_capacity(occupied.shared)
    budget = budget_capacity(quota, measured.bound)
    capacity = replace(measured, count=min(measured.count, budget.value))
    places = run_places()
    if budget.value < budget.physical:
        places = replace(places or RunPlaces(), budget=budget.value)
    return HeadlessAdmissionStatus(
        capacity=capacity,
        pressure=pressure_for(quota=quota, metered=metered),
        occupied=occupied,
        places=places,
        blocked=blocked,
        blocked_by=blocked_by,
        pools=pools,
        unpaced=measured,
    )


@request_scope()
def agent_admission_verdict() -> AgentAdmission:
    try:
        status = headless_admission_status()
        verdict = status.verdict()
    except Exception as error:
        logger.warning("headless admission probe failed; admission unmeasured", exc_info=True)
        admission_unmeasured("headless", error=error)
        return AgentAdmission.unmeasured(error)
    try:
        reason = verdict.denied_reason()
        decision = AdmissionDecision(
            admit=reason is None,
            reason=status.capacity.reason if reason is None else status.recorded_refusal(),
            ceiling=status.capacity.count,
            braked=status.capacity.hold,
            cause=MEASURED_HOST_CAUSE if status.capacity.hold else "",
        )
        record_admission_decision(decision=decision, pressure=status.pressure, lane="headless")
    except Exception:
        logger.exception("headless admission telemetry failed; retaining the computed verdict")
    return verdict


@request_scope()
def headless_admission_status() -> HeadlessAdmissionStatus:
    blocked = claim_admission_block_reason()
    return _read_admission(
        blocked=blocked, blocked_by=(claim_block_hold() if blocked else None) or AdmissionHold.PAUSED
    )


def headless_capacity() -> Decision:
    return headless_admission_status().capacity


def agent_admission_denied_reason(phase: str = "") -> str | None:
    return agent_admission_verdict().denied_reason(phase)


def pending_lane_denial(task_obj: "ClaimCandidate") -> str | None:
    if task_obj.status != TaskStatus.PENDING:
        return None
    if refusal := start_denial(task_obj):
        return refusal
    verdict = agent_admission_verdict().reconciled().pool_verdict(task_obj)
    if seated_pending_rows(_task_model().objects.filter(pk=task_obj.pk), timezone.now()).exists():
        if is_coordinating(task_obj.phase):
            return verdict.coordinating_denied(task_obj.pk)
        return verdict.claim_denied_reason(task_obj.phase, seated=True, task_pk=task_obj.pk)
    return (
        None
        if verdict.admit(task_obj.pk, task_obj.phase, at="execution claim")
        else "measured seat unavailable or reserved for expedited work"
    )

"""Seat predicates shared by task admission probes and conditional writes.

An admitted pending task keeps its seat through the runner handoff for five minutes, while it is due.
After that, or once it is parked into the future, the seat is released so it cannot hold the lane closed.
"""

from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import NamedTuple, cast

from django.apps import apps
from django.db import DEFAULT_DB_ALIAS, models, transaction
from django.db.models import Exists, OuterRef, Q
from django.db.models.functions import Cast, Coalesce, Concat
from django.db.models.lookups import LessThan
from django.utils import timezone

from teatree.core.managers_task_claim import ClaimOrder, TaskClaim, _claimable_now_q
from teatree.core.modelkit.advisory_lock import advisory_transaction_lock
from teatree.core.modelkit.due_date import due_now_q
from teatree.core.modelkit.gate_registry import get_resolver
from teatree.core.modelkit.loop_run_registry import CONTEXTUAL_LOOP_PHASES
from teatree.core.modelkit.loop_runs import loop_run_leases, loop_task_q, periodic_loop_kind
from teatree.core.modelkit.phases import (
    ANSWERING_PHASES,
    ARCHITECTURAL_REVIEW_PHASE,
    COORDINATING_PHASE,
    LOOP_LANE_PHASES,
    MAINTENANCE_PHASES,
    CheapClass,
    PhaseCost,
    cheap_phase_spellings,
    normalize_phase,
    phase_set_spellings,
    phase_spellings,
)
from teatree.core.modelkit.task_status import TaskStatus
from teatree.core.modelkit.ticket_kind import TicketRole
from teatree.types import AskerLevel

ADMITTED_INFLIGHT_WINDOW = timedelta(minutes=5)
#: The factory's one coordinator: every admin message reaches the single admin coordinating session.
ADMIN_COORDINATING_SEATS = 1
#: A colleague's or an unknown asker's read-only conversations, one per conversation, beside the admins' seat.
NON_ADMIN_COORDINATING_SEATS = 2
#: The worker gives each coordinating seat its own executor.
COORDINATING_SEATS = ADMIN_COORDINATING_SEATS + NON_ADMIN_COORDINATING_SEATS
#: The fewest agent seats from which one is held for expedited work; a smaller pool only puts expedited work first.
EXPEDITED_SEAT_FROM = 3
#: Seats a task claim leaves free for the worker's own short runs (a CLI turn, a probe); its jobs have their own pool.
WORKER_SEATS = 1
#: A worker with fewer seats than this keeps none back from its tasks.
WORKER_SEATS_FROM = 4


def _task_model() -> type[models.Model]:
    return apps.get_model("core", "Task")


def _cheap_phase_q(cheap_class: CheapClass | None = None) -> Q:
    return Q(phase__in=cheap_class.spellings() if cheap_class is not None else cheap_phase_spellings())


def _answering_phase_q() -> Q:
    """Every row of the owner-answering class (its phases carry no short-verb aliases)."""
    return Q(phase__in=ANSWERING_PHASES)


def _unseated_q(now: datetime) -> Q:
    """A row holding no live seat: never admitted, or its seat lapsed with the window."""
    return Q(admitted_at__isnull=True) | Q(admitted_at__lte=now - ADMITTED_INFLIGHT_WINDOW)


def lane_membership_q(lane: PhaseCost | CheapClass | None) -> Q:
    """Expensive is the complement of the named lanes so unregistered work stays braked."""
    if lane is PhaseCost.CHEAP:
        return _cheap_phase_q()
    if lane is PhaseCost.ANSWERING:
        return _answering_phase_q()
    if lane is PhaseCost.ARCHITECTURAL_REVIEW:
        return Q(phase=ARCHITECTURAL_REVIEW_PHASE)
    if lane is PhaseCost.MAINTENANCE:
        return Q(phase__in=MAINTENANCE_PHASES)
    if lane is PhaseCost.EXPENSIVE:
        return ~(
            _cheap_phase_q()
            | _answering_phase_q()
            | Q(phase=ARCHITECTURAL_REVIEW_PHASE)
            | Q(phase__in=MAINTENANCE_PHASES)
        )
    return _cheap_phase_q(lane)


def on_its_own_merge_request_q() -> Q:
    """A row on an author ticket keyed on the open merge request it delivers, where a review armed for it lands."""
    pull_request = apps.get_model("core", "PullRequest")
    keyed = pull_request.objects.open_of(OuterRef("ticket_id")).filter(url__iexact=OuterRef("ticket__issue_url"))
    return Q(ticket__role=TicketRole.AUTHOR) & Q(Exists(keyed))


def _review_row_q() -> Q:
    """A review row: on a reviewer ticket, or on the author ticket keyed on the merge request it reviews."""
    return _cheap_phase_q(CheapClass.REVIEW) & (Q(ticket__role=TicketRole.REVIEWER) | on_its_own_merge_request_q())


def own_review_q() -> Q:
    """A review of a merge request that is the owner's or the factory's own, by the marks its minting site recorded."""
    dispatch_model = apps.get_model("core", "AutoReviewDispatch")
    armed = Exists(dispatch_model.objects.filter(task_id=OuterRef("pk")))
    # ``review_origin`` is ``ticket_review_admission.ORIGIN_KEY`` / ``OWN``, which this module cannot import.
    marks = Q(ticket__extra__review_origin="own") | Q(armed)
    marks |= Q(ticket__extra__has_key="self_pr_review_variant")
    return _review_row_q() & marks


def loop_lane_q() -> Q:
    """Periodic tasks and staged reviews and cards, which are outside the measured booking count."""
    return Q(phase__in=phase_set_spellings(LOOP_LANE_PHASES)) | loop_task_q() | _review_row_q()


class SeatedApart:
    """Rows on a seat of their own, left out of the shared run count: loop-created rows, the owner's conversation."""

    @staticmethod
    def coordinating() -> Q:
        """Every row of the coordinating phase, whichever spelling it was stored with."""
        return Q(phase__in=phase_spellings(COORDINATING_PHASE))

    @staticmethod
    def shared_rows() -> Q:
        """The rows the shared run count holds."""
        return ~loop_lane_q() & ~SeatedApart.coordinating()

    @staticmethod
    def occupancy(now: datetime, *, active_leases: frozenset[str] | None = None) -> "RunPoolOccupancy":
        """Read reserved seats and staged work from pending bookings and live claims."""
        seated = _lane_occupancy_q(now, lane=None)
        coordinating = SeatedApart.coordinating()
        resident = coordinating & _admin_asked_q()
        periodic = loop_task_q()
        lease_by_kind = loop_run_leases()
        staged = (loop_lane_q() | coordinating) & ~(periodic | resident)
        counts = (
            _task_model()
            .objects.exclude(status__in=TaskStatus.terminal())
            .aggregate(
                loop=models.Count("pk", filter=seated & loop_lane_q()),
                coordinating=models.Count("pk", filter=seated & coordinating),
                coordinator_occupied=models.Count("pk", filter=seated & resident),
                work_occupied=models.Count(
                    "pk", filter=seated & (SeatedApart.shared_rows() | (staged & Q(status=TaskStatus.CLAIMED)))
                ),
                queue_depth=models.Count("pk"),
                **{
                    f"loop_duty_{kind}": models.Count("pk", filter=seated & loop_task_q(kind)) for kind in lease_by_kind
                },
            )
        )
        if active_leases is None:
            leased = apps.get_model("core", "LoopLease").objects.filter(
                name__in=lease_by_kind.values(), lease_expires_at__gt=now
            )
            active_leases = frozenset(leased.exclude(owner="").values_list("name", flat=True))
        loop_occupied = sum(
            bool(lease in active_leases or counts[f"loop_duty_{kind}"]) for kind, lease in lease_by_kind.items()
        )
        return RunPoolOccupancy(
            loop=counts["loop"],
            coordinating=counts["coordinating"],
            work_occupied=counts["work_occupied"],
            loop_occupied=loop_occupied,
            loop_places=len(lease_by_kind),
            coordinator_occupied=counts["coordinator_occupied"],
            queue_depth=counts["queue_depth"],
        )


class RunPoolOccupancy(NamedTuple):
    loop: int = 0
    coordinating: int = 0
    work_occupied: int = 0
    loop_occupied: int = 0
    loop_places: int = 0
    coordinator_occupied: int = 0
    coordinator_places: int = ADMIN_COORDINATING_SEATS
    queue_depth: int = 0


def _ranked(rows: models.QuerySet, held: Q) -> models.QuerySet:
    # A contender's own provisional booking must not count against its requester.
    order = cast("ClaimOrder", get_resolver("admission_claim_order")(occupied=held))
    return rows.alias(**order.annotations).order_by(*order.order_by)


class RunPool(NamedTuple):
    ceiling: int
    ordinary: int
    cheap_only: bool

    @staticmethod
    def ordinary_rows() -> Q:
        return SeatedApart.shared_rows() & ~due_now_q("ticket__")

    def waiting_expedited(self) -> models.QuerySet:
        waiting = waiting_for_admission_rows(_task_model().objects.all(), timezone.now())
        return self.runnable(waiting.filter(SeatedApart.shared_rows(), due_now_q("ticket__")))

    def runnable(self, rows: models.QuerySet) -> models.QuerySet:
        rows = self.allowed_by_pressure(rows)
        dispatchable = get_resolver("dispatchable_for_claim")
        runnable = [row.pk for row in rows.select_related("ticket") if dispatchable(row)]
        return rows.model.objects.filter(pk__in=runnable)

    @staticmethod
    def held(now: datetime) -> Q:
        return SeatedApart.shared_rows() & _lane_occupancy_q(now, lane=None)

    def places_left(self, held: Q) -> int:
        return max(0, self.ceiling - _task_model().objects.filter(held).count())

    def ordinary_places_left(self, held: Q) -> int:
        return max(0, self.ordinary - _task_model().objects.filter(self.ordinary_rows(), held).count())

    def has_place_for(self, task_pk: int, now: datetime) -> bool:
        held = self.held(now)
        if not self.places_left(held):
            return False
        task = self.allowed_by_pressure(_task_model().objects.filter(pk=task_pk))
        if self.ordinary != self.ceiling and not self.ordinary_places_left(held):
            task = task.exclude(self.ordinary_rows())
        return task.exists()

    def room(self, now: datetime, task_pk: int) -> Q:
        held = self.held(now)
        waiting = self.waiting_expedited()
        candidates = waiting | waiting.model.objects.filter(pk=task_pk).exclude(Exists(_held_checkouts(now)))
        return SeatedApart.shared_rows() & self.keep(candidates, held)

    def keep(self, candidates: models.QuerySet, held: Q) -> Q:
        eligible = self.eligible(candidates, held)
        return Q(pk__in=_ranked(eligible, held).values("pk")[: self.places_left(held)])

    def allowed_by_pressure(self, rows: models.QuerySet) -> models.QuerySet:
        return rows.filter(_cheap_phase_q() | _answering_phase_q()) if self.cheap_only else rows

    def eligible(self, candidates: models.QuerySet, held: Q) -> models.QuerySet:
        candidates = self.allowed_by_pressure(candidates)
        if self.ordinary == self.ceiling:
            return candidates
        ordinary = self.ordinary_rows()
        allowed = _ranked(candidates.filter(ordinary), held).values("pk")[: self.ordinary_places_left(held)]
        return candidates.filter(~ordinary | Q(pk__in=allowed))

    def can_claim(
        self, task_pk: int, now: datetime, *, holders: list[int] | None = None, free: int | None = None
    ) -> bool:
        tasks = _task_model().objects
        target = tasks.filter(pk=task_pk)
        if not target.exclude(_review_row_q() | SeatedApart.coordinating()).exists():
            return True
        shared = SeatedApart.shared_rows()
        held = shared & Q(status=TaskStatus.CLAIMED, lease_expires_at__gt=now) & ~Q(pk=task_pk)
        pending = _lane_occupancy_q(now, lane=None) & Q(status=TaskStatus.PENDING)
        if holders is not None:
            held = Q(pk__in=holders) & shared
        pending_rows = tasks.filter(pending).exclude(Exists(_held_checkouts(now)))
        candidates = self.runnable(pending_rows.filter(shared)) | self.waiting_expedited() | target.filter(shared)
        admitted = candidates.filter(self.keep(candidates, held))
        if free is None:
            return admitted.filter(pk=task_pk).exists()

        runner = get_resolver("deterministic_phase_runner")
        pod_tasks = [pk for pk, phase in admitted.values_list("pk", "phase") if runner(phase) is None]
        staged = loop_lane_q() & ~loop_task_q()
        loops = self.runnable(pending_rows.filter(staged)) | self.allowed_by_pressure(target.filter(staged))
        contenders = tasks.filter(pk__in=pod_tasks) | loops
        winners = _ranked(contenders, held).values("pk")[: max(0, free)]
        return target.filter(pk__in=winners).exists()


@dataclass(frozen=True)
class RunPlaces:
    """One capacity for all task pod sizes, subject to the overlay's physical bound if known."""

    total: int | None = None
    cheap_only: bool = False
    budget: int | None = None

    @staticmethod
    def checkout_held_by_another(task_pk: int, now: datetime) -> bool:
        holders = _held_checkouts(now).exclude(occupied_by=f"task:{task_pk}")
        return _task_model().objects.filter(Exists(holders), pk=task_pk).exists()

    @staticmethod
    def booking_measures() -> tuple[bool, int]:
        """Two stamps of different rows must not both see the last place free."""
        advisory_transaction_lock("measured-task-admission")
        return _recorded_measures()

    @staticmethod
    def available() -> int:
        peril, count = _recorded_measures()
        return 0 if peril else count

    @transaction.atomic
    def release_excess_pending(self, now: datetime) -> bool:
        if self.total is not None:
            return False
        peril, measured = self.booking_measures()
        pool = self.admission_pool(measured)
        if peril or not pool.ceiling:
            return False
        waiting = pool.waiting_expedited()
        seated = _task_model().objects.filter(SeatedApart.shared_rows(), _lane_occupancy_q(now, lane=None))
        running = seated.filter(status=TaskStatus.CLAIMED)
        pending = seated.filter(status=TaskStatus.PENDING)
        competing = pool.runnable(pending.exclude(Exists(_held_checkouts(now)))) | waiting
        retained = pool.keep(competing, Q(pk__in=running.values("pk")))
        return bool(pending.exclude(retained).update(admitted_at=None))

    def task_count(self, measured: int) -> int:
        """A fixed installation reports task places. A pod worker also runs its own short turns."""
        if self.total is not None:
            return min(measured, self.total)
        if self.budget is not None:
            measured = min(measured, self.budget)
        return measured - WORKER_SEATS if measured >= WORKER_SEATS_FROM else measured

    def admission_pool(self, measured: int, *, booked_under: int | None = None) -> RunPool:
        ceiling = self.task_count(measured)
        if booked_under is not None:
            ceiling = min(ceiling, booked_under)
        return RunPool(ceiling, ceiling - 1 if ceiling >= EXPEDITED_SEAT_FROM else ceiling, self.cheap_only)


def in_loop_lane(phase: str, task_pk: int | None = None) -> bool:
    """:func:`loop_lane_q` for one row; a review is a member by its ticket, so only a row's pk can answer for it."""
    if normalize_phase(phase) in LOOP_LANE_PHASES:
        return True
    if task_pk is None or (
        CheapClass.of(phase) is not CheapClass.REVIEW and normalize_phase(phase) not in CONTEXTUAL_LOOP_PHASES
    ):
        return False
    return _task_model().objects.filter(loop_lane_q(), pk=task_pk).exists()


def _lane_occupancy_q(now: datetime, *, lane: PhaseCost | CheapClass | None) -> Q:
    """Count and conditionally stamp seats with the same occupancy predicate."""
    return (lane_membership_q(lane) if lane is not None else Q()) & (
        Q(status=TaskStatus.CLAIMED, lease_expires_at__gt=now)
        | (Q(status=TaskStatus.PENDING, admitted_at__gt=now - ADMITTED_INFLIGHT_WINDOW) & _claimable_now_q(now))
    )


def _lane_under_ceiling(
    now: datetime,
    ceiling: int,
    *,
    lane: PhaseCost | CheapClass | None,
    within: Q | None = None,
) -> LessThan:
    """Coalesce the missing group to zero so an empty lane can admit its first task."""
    rows = _task_model().objects.filter(_lane_occupancy_q(now, lane=lane))
    if within is not None:
        rows = rows.filter(within)
    occupied = rows.order_by().values(_lane=models.Value(1)).annotate(seats=models.Count("*")).values("seats")[:1]
    return LessThan(
        Coalesce(models.Subquery(occupied, output_field=models.IntegerField()), models.Value(0)),
        ceiling,
    )


def seated_pending_rows(queryset: models.QuerySet, now: datetime) -> models.QuerySet:
    """PENDING rows still inside their admission window — the complement of :func:`_unseated_q`."""
    return queryset.filter(status=TaskStatus.PENDING).exclude(_unseated_q(now))


def _held_checkouts(now: datetime) -> models.QuerySet:
    """The live holds on the checkout the outer task runs in that no finished, ownerless task left behind.

    A part's task runs in its own checkout alone and a ticket's own task in the ticket's, so sibling parts never wait.
    """
    worktree_model = apps.get_model("core", "Worktree")
    part_model = apps.get_model("core", "TaskPart")
    outer_is_a_part = Exists(part_model.objects.filter(task_id=OuterRef(OuterRef("pk"))))
    outer_checkout = Q(pk=OuterRef("part__worktree_id")) | (Q(part__isnull=True) & ~outer_is_a_part)
    finished_unowned_holders = (
        _task_model()
        .objects.filter(
            ticket_id=models.OuterRef("ticket_id"),
            status__in=TaskStatus.terminal(),
            owner_pid__isnull=True,
        )
        .annotate(holder=Concat(models.Value("task:"), Cast("pk", models.CharField())))
        .values("holder")
    )
    return (
        worktree_model.objects.filter(ticket_id=models.OuterRef("ticket_id"), occupancy_expires_at__gt=now)
        .filter(outer_checkout)
        .exclude(occupied_by="")
        .exclude(occupied_by__in=models.Subquery(finished_unowned_holders))
    )


def _due_unseated_rows[Query: models.QuerySet](queryset: Query, now: datetime) -> Query:
    due = queryset.filter(_claimable_now_q(now), _unseated_q(now), status=TaskStatus.PENDING)
    return TaskClaim.without_waiting_ticket(due)


def waiting_for_admission_rows[Query: models.QuerySet](queryset: Query, now: datetime) -> Query:
    """Due, unseated PENDING rows whose ticket has no held checkout requiring a live holder."""
    return _due_unseated_rows(queryset, now).exclude(models.Exists(_held_checkouts(now))).select_related("ticket")


def _held_checkout_rows(queryset: models.QuerySet, now: datetime) -> models.QuerySet:
    """The due, unseated rows :func:`waiting_for_admission_rows` leaves out, each with the holder of its checkout."""
    holder = models.Subquery(_held_checkouts(now).values("occupied_by")[:1])
    return _due_unseated_rows(queryset, now).annotate(held_by=holder).filter(held_by__isnull=False)


def _rearm_parked_behind_rows(queryset: models.QuerySet, now: datetime, *, holder: str, holder_session: str) -> int:
    """Make due now, seatless, each parked row whose newest attempt was refused by ``(holder, holder_session)``."""
    attempt_model = apps.get_model("core", "TaskAttempt")
    parked = queryset.filter(status=TaskStatus.PENDING, not_before__gt=now)
    newest = attempt_model.objects.effective().filter(task=models.OuterRef("pk")).order_by("-pk").values("pk")[:1]
    behind = attempt_model.objects.filter(
        pk__in=parked.annotate(newest_attempt=models.Subquery(newest)).values("newest_attempt"),
        result__occupied_by__holder=holder,
        result__occupied_by__session=holder_session,
    )
    return parked.filter(pk__in=behind.values("task_id")).update(not_before=now, admitted_at=None)


def _admin_asked_q() -> Q:
    """A row whose recorded asker is an admin; a missing or other level is not."""
    return Q(slack_origin__asker_level=AskerLevel.ADMIN)


def coordinating_asker_is_admin(task_pk: int) -> bool:
    """The seat and overload rule per asker level: only an admin's conversation passes an overloaded host."""
    return _task_model().objects.filter(_admin_asked_q(), pk=task_pk).exists()


def _coordinating_seat_free(now: datetime, task_pk: int, *, admin: bool) -> Q:
    """True while the row's asker class has a free coordinating seat.

    The admins share one seat, so two admin coordinating sessions never run at once. A colleague's row also needs its
    conversation (the thread its own Slack origin names, or its whole ticket) to hold no seat.
    """
    coordinating = SeatedApart.coordinating()
    seated = _task_model().objects.filter(_lane_occupancy_q(now, lane=None), coordinating)
    admins = seated.filter(_admin_asked_q()).values("pk")
    if admin:
        return Q(_lane_under_ceiling(now, ADMIN_COORDINATING_SEATS, lane=None, within=Q(pk__in=admins)))
    row = _task_model().objects.filter(pk=task_pk).values("ticket_id", "slack_origin").first()
    if row is None:
        return Q(pk__in=[])
    origin = row["slack_origin"] if isinstance(row["slack_origin"], dict) else {}
    conversation = Q(ticket_id=row["ticket_id"])
    if origin.get("slack_ts"):
        conversation &= Q(slack_origin__channel=origin.get("channel", ""), slack_origin__slack_ts=origin["slack_ts"])
    others = coordinating & ~Q(pk__in=admins)
    return ~Q(models.Exists(seated.filter(conversation))) & Q(
        _lane_under_ceiling(now, NON_ADMIN_COORDINATING_SEATS, lane=None, within=others)
    )


@dataclass
class _MeasuredAdmissionSeam:
    read: Callable[[], tuple[bool, int]] | None = None

    def register(self, read: Callable[[], tuple[bool, int]]) -> None:
        self.read = read


#: Set at app-ready: teatree.core.admission reaches the models through this module, so it cannot be imported here.
_MEASURED_ADMISSION = _MeasuredAdmissionSeam()
register_recorded_measures = _MEASURED_ADMISSION.register


def _recorded_measures() -> tuple[bool, int]:
    """Whether a peril is recorded, and the latest measured count: re-read at the booking itself."""
    if _MEASURED_ADMISSION.read is None:
        msg = "no recorded measures registered; CoreConfig.ready() must run before a booking"
        raise RuntimeError(msg)
    return _MEASURED_ADMISSION.read()


@transaction.atomic
def record_measured_admission(
    queryset: models.QuerySet,
    task_pk: int,
    ceiling: int | None,
    *,
    coordinating: bool = False,
    places: RunPlaces | None = None,
) -> bool:
    peril, recorded_count = RunPlaces.booking_measures()
    now = timezone.now()
    seat = queryset.filter(_claimable_now_q(now), _unseated_q(now), pk=task_pk)
    if coordinating:
        admin = coordinating_asker_is_admin(task_pk)
        if not admin and peril:
            return False
        return TaskClaim.book(seat.filter(_coordinating_seat_free(now, task_pk, admin=admin)), task_pk, now)
    # A peril or a smaller bound recorded since the caller's verdict wins: an older, larger verdict never books past it.
    if peril:
        return False
    pool = (places or RunPlaces()).admission_pool(recorded_count, booked_under=ceiling)
    # A pool with no place this task may take keeps no candidate, so the walk skips building its room query.
    if not pool.has_place_for(task_pk, now):
        return False
    return TaskClaim.book(seat.filter(pool.room(now, task_pk)), task_pk, now)


class LoopPlace:
    """The one run place of each registered loop duty, apart from the work places."""

    @staticmethod
    def kind_of(phase: str, task_pk: int) -> str | None:
        if normalize_phase(phase) not in CONTEXTUAL_LOOP_PHASES:
            return periodic_loop_kind(phase)
        kind = _task_model().objects.filter(pk=task_pk).values_list("loop_duty", flat=True).first()
        return periodic_loop_kind(phase, kind or "")

    @staticmethod
    @contextmanager
    def locked(kind: str, *, using: str = DEFAULT_DB_ALIAS) -> Generator[bool]:
        with transaction.atomic(using=using):
            advisory_transaction_lock(f"loop-run-admission:{kind}", using=using)
            yield _recorded_measures()[0]

    @staticmethod
    def book(queryset: models.QuerySet, task_pk: int) -> bool:
        """A periodic run books the one place of its duty; a staged review or card books with no count."""
        rows = queryset.filter(loop_lane_q(), pk=task_pk)
        candidate = rows.values_list("phase", "loop_duty").first()
        if candidate is None:
            return False
        if (kind := periodic_loop_kind(*candidate)) is not None:
            with LoopPlace.locked(kind, using=queryset.db) as peril:
                now = timezone.now()
                free = _lane_under_ceiling(now, 1, lane=None, within=loop_task_q(kind))
                due = rows.filter(_claimable_now_q(now), _unseated_q(now), free)
                return not peril and TaskClaim.book(due, task_pk, now)
        # Only the seat count is skipped: a peril recorded since the caller's verdict still refuses the booking.
        if _recorded_measures()[0]:
            return False
        now = timezone.now()
        return TaskClaim.book(rows.filter(_claimable_now_q(now), _unseated_q(now)), task_pk, now)

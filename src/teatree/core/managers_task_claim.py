"""Task-claim admission predicate + claim ordering.

Split out of :mod:`teatree.core.managers` (mirrors the ``managers_overlay`` /
``loop_lease_manager`` carves) so the "when is a task claimable, and in what
order" concern lives in one self-describing leaf. :mod:`teatree.core.managers`
re-exports :class:`ClaimOrder` and :func:`_claimable_now_q`, so existing
``from teatree.core.managers import …`` call sites (``loop.queue_drain``,
``core.tasks``, ``core.models.task_claim``) are unchanged.
"""

import logging
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import ClassVar, Protocol, cast

from django.apps import apps
from django.db import transaction
from django.db.models import F, Model, Q, QuerySet
from django.db.models.expressions import BaseExpression, OrderBy

from teatree.config import worker_is_quiescing
from teatree.core.admission.claim_schema_skew import code_behind_schema, schema_behind_code
from teatree.core.admission.generation_admission import generation_admission_refusal, reopen_own_stranded_drain
from teatree.core.modelkit.due_date import due_now_rank
from teatree.core.modelkit.task_status import TaskStatus
from teatree.generation import current_generation
from teatree.request_cache import request_scope

logger = logging.getLogger(__name__)


@dataclass
class ProcessExit:
    reason: str = ""

    def begin(self, reason: str) -> None:
        self.reason = reason


process_exit = ProcessExit()


@dataclass(frozen=True)
class ClaimOrder:
    """Optional ordering for :meth:`TaskManager.claim_next_pending`.

    Bundles the ``.annotate()`` kwargs and the resulting ``order_by`` fields so a
    caller can pick the claim order (admission priority: a queued TODO/followup
    before a new-ticket auto-start) through one parameter. A caller that names none
    claims :meth:`due_first`.
    """

    annotations: dict[str, BaseExpression]
    order_by: tuple[str | OrderBy, ...]

    @classmethod
    def due_first(cls) -> "ClaimOrder":
        return cls(annotations={"_due_first": due_now_rank("ticket__")}, order_by=("-_due_first", "pk"))


def _claimable_now_q(now: datetime) -> Q:
    """The ``not_before`` admission predicate — a task is claimable now iff not window-parked.

    A null ``not_before`` (every task never limit-parked) or an elapsed one is claimable; a
    future ``not_before`` (a task parked behind an exhausted usage window) is skipped until
    the window re-arms. Shared by both claim paths so the gate can never drift between "is
    there work" and the actual claim.
    """
    return Q(not_before__isnull=True) | Q(not_before__lte=now)


class _WaitingTicket(Protocol):
    @classmethod
    def without_waiting_work(cls, tasks: QuerySet, now: datetime | None) -> QuerySet: ...

    def work_wait_reason(self, *, phase: str) -> str: ...

    def refuse_waiting_work(self, *, phase: str) -> None: ...


class _ClaimedRow(Protocol):
    ticket_id: int
    phase: str
    ticket: object


def _ticket_model() -> type[Model]:
    return apps.get_model("core", "Ticket")


@dataclass(frozen=True)
class TaskClaim:
    claimed_by: str
    claimed_by_session: str
    lease_seconds: int

    @staticmethod
    def without_waiting_ticket[Query: QuerySet](tasks: Query, now: datetime | None = None) -> Query:
        return cast("Query", cast("type[_WaitingTicket]", _ticket_model()).without_waiting_work(tasks, now))

    def write[Row: Model](
        self, candidates: QuerySet[Row], task_pk: int, now: datetime, *, pass_waiting: bool = False
    ) -> Row | None:
        """A waiting ticket refuses the claim; *pass_waiting* leaves the row unclaimed instead."""
        from teatree.core.claim_liveness import current_owner

        owner_pid, owner_pid_namespace = current_owner()
        return self._write_ready(
            candidates,
            task_pk,
            now,
            pass_waiting=pass_waiting,
            status=TaskStatus.CLAIMED,
            claimed_by=self.claimed_by,
            claimed_by_session=self.claimed_by_session,
            claimed_generation=current_generation(),
            claimed_at=now,
            heartbeat_at=now,
            lease_expires_at=now + timedelta(seconds=self.lease_seconds),
            owner_pid=owner_pid,
            owner_pid_namespace=owner_pid_namespace,
            owner_driving_since=None,
            orphaned_claim=None,
        )

    @classmethod
    def book(cls, candidates: QuerySet, task_pk: int, now: datetime) -> bool:
        return cls._write_ready(candidates, task_pk, now, booking=True, admitted_at=now) is not None

    @staticmethod
    def _write_ready[Row: Model](
        candidates: QuerySet[Row],
        task_pk: int,
        now: datetime,
        *,
        booking: bool = False,
        pass_waiting: bool = False,
        **fields: object,
    ) -> Row | None:
        with transaction.atomic(using=candidates.db):
            won = candidates.filter(_claimable_now_q(now), pk=task_pk).update(**fields)
            if not won:
                return None
            task = candidates.model.objects.using(candidates.db).get(pk=task_pk)
            row = cast("_ClaimedRow", task)
            # Ticket settlement can hold the ticket while retiring this task.
            ticket = cast(
                "_WaitingTicket | None",
                _ticket_model()
                .objects.using(candidates.db)
                .select_for_update(no_key=True, skip_locked=True)
                .filter(pk=row.ticket_id)
                .first(),
            )
            if ticket is None or ((booking or pass_waiting) and ticket.work_wait_reason(phase=row.phase)):
                transaction.set_rollback(True, using=candidates.db)
                return None
            if not booking:
                ticket.refuse_waiting_work(phase=row.phase)
            row.ticket = ticket
            return task


class ClaimTicket(Protocol):
    @property
    def issue_url(self) -> str: ...

    @property
    def requested_by(self) -> str: ...

    @property
    def overlay(self) -> str: ...


class ClaimCandidate(Protocol):
    @property
    def ticket(self) -> ClaimTicket: ...

    @property
    def pk(self) -> int: ...

    @property
    def phase(self) -> str: ...

    @property
    def loop_duty(self) -> str: ...

    @property
    def status(self) -> str: ...

    def slack_answer_context(self) -> Mapping[str, object]: ...


@dataclass
class _FleetAdmissionSeam:
    refusal: Callable[[], str] | None = None
    task_refusal: Callable[[ClaimCandidate], str | None] | None = None


#: Set at app-ready: importing ``teatree.loops.enable_verdict`` here would cycle through the models.
_FLEET_ADMISSION = _FleetAdmissionSeam()


def register_fleet_admission_refusal(refusal: Callable[[], str]) -> None:
    _FLEET_ADMISSION.refusal = refusal


def register_task_admission(refusal: Callable[[ClaimCandidate], str | None]) -> None:
    _FLEET_ADMISSION.task_refusal = refusal


class SeatGate:
    """Whether a claim holds a seat; the overlay's sandbox registers it at app-ready, so this leaf imports none."""

    factory: ClassVar[Callable[[], Callable[[ClaimCandidate], str]] | None] = None

    @classmethod
    def open(cls) -> Callable[[ClaimCandidate], str]:
        """Probe for an idle slot before the claim's transaction opens; the check names why no seat is promised."""
        if cls.factory is None:
            msg = "the seat gate is not registered; CoreConfig.ready() must run before claims"
            raise RuntimeError(msg)
        return cls.factory()


def task_admission_refusal(task: ClaimCandidate) -> str | None:
    if _FLEET_ADMISSION.task_refusal is None:
        msg = "task admission is not registered; CoreConfig.ready() must run before claims"
        raise RuntimeError(msg)
    return _FLEET_ADMISSION.task_refusal(task)


def _fleet_admission_refusal() -> str:
    if _FLEET_ADMISSION.refusal is None:
        msg = "no fleet admission verdict registered — teatree.core.apps.CoreConfig.ready() must run before a claim"
        raise RuntimeError(msg)
    return _FLEET_ADMISSION.refusal()


def drain_block_reason() -> str:
    """The refusals that mean THIS worker is going away, so an in-flight run checkpoints rather than finishes."""
    if process_exit.reason:
        return process_exit.reason
    if worker_is_quiescing():
        return "this worker is quiescing for a rolling deploy"
    return generation_admission_refusal()


@request_scope()
def claim_admission_block_reason() -> str:
    """Why NO task may be claimed right now, or ``""`` to admit — the ONE admission composition.

    Every path that starts work — both claim paths, ``execute_task``, the enqueue verdict and
    the tick's re-dispatch sweeps — calls this rather than restating the boolean, so a third
    admission direction can never be added to one site and forgotten at the other.
    """
    if drain_reason := drain_block_reason():
        return drain_reason
    if schema_behind_code():
        return "the control DB is behind this code"
    if code_behind_schema():
        return "this process is behind the applied schema"
    return _fleet_admission_refusal()


#: A default-DB generation ``set_worker_quiescing`` advances, because the setting itself may live on the config DB.
QUIESCE_FENCE = "fence:worker-quiescing"
QUIESCE_SETTING_KEY = "worker_quiescing"


def quiesce_fence_generation(*, lock: bool = False) -> int:
    rows = apps.get_model("core", "LoopLease").objects.filter(name=QUIESCE_FENCE)
    if lock:
        rows = rows.select_for_update()  # select-for-update: caller-atomic
    return rows.values_list("generation", flat=True).first() or 0


def advance_quiesce_fence() -> None:
    lease_model = apps.get_model("core", "LoopLease")
    with transaction.atomic():
        lease_model.objects.get_or_create(name=QUIESCE_FENCE)
        lease_model.objects.filter(name=QUIESCE_FENCE).update(generation=F("generation") + 1)


@dataclass(frozen=True, slots=True)
class ClaimWindow:
    refusal: str
    fence_generation: int

    def quiesce_landed(self) -> bool:
        return quiesce_fence_generation() != self.fence_generation


@contextmanager
def claim_window() -> Generator[ClaimWindow]:
    """The admission re-read and the claim in one transaction, fenced against a quiesce that commits in between.

    One request scope spans the window, so the loop enable state is read once per claim, not once per check.
    """
    with transaction.atomic(), request_scope():
        generation = quiesce_fence_generation(lock=True)
        reopen_own_stranded_drain()
        yield ClaimWindow(refusal=claim_admission_block_reason(), fence_generation=generation)


@contextmanager
def redispatch_window() -> Generator[str]:
    """A re-dispatch's write transaction, yielding the claim refusal read inside it so a stop committed first wins."""
    with transaction.atomic():
        yield claim_admission_block_reason()


def claim_when_admitted(claim: Callable[[], object], *, task: ClaimCandidate | None = None) -> str:
    """Run *claim* in the fenced claim window; return why it was not admitted, or ``""`` once it holds.

    Given the *task*, the claim holds only with a seat promised to it, and a refused seat rolls the claim back.
    """
    no_seat = SeatGate.open() if task is not None else None
    with claim_window() as window:
        if window.refusal:
            return window.refusal
        claim()
        if task is not None and no_seat is not None and (reason := no_seat(task)):
            transaction.set_rollback(True)
            return reason
        if window.quiesce_landed():
            transaction.set_rollback(True)
            return "the worker began quiescing during the claim"
    return ""

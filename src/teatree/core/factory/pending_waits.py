"""Every PENDING row's age, lane and why it still waits — what ``t3 worker status`` shows beside the verdict."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, TypedDict, cast

from django.db.models import Case, F, OuterRef, Subquery, When

from teatree.core.admission_priority import ADMISSION_ORDER, admission_priority_annotations
from teatree.core.managers import ADMITTED_INFLIGHT_WINDOW
from teatree.core.managers_task_claim import _claimable_now_q
from teatree.core.modelkit.phases import CheapClass, phase_cost
from teatree.core.models import Task, TaskAttempt
from teatree.core.models.usage_window_state import PARK_ERROR_PREFIXES

if TYPE_CHECKING:
    from teatree.core.agent_admission import AgentAdmission


class PendingWaitJson(TypedDict):
    task: int
    phase: str
    lane: str
    age_minutes: int
    reason: str
    stale: bool


@dataclass(frozen=True, slots=True)
class PendingWait:
    task_pk: int
    phase: str
    lane: str
    age_minutes: int
    reason: str
    stale: bool
    parked: bool

    def as_json(self) -> PendingWaitJson:
        return PendingWaitJson(
            task=self.task_pk,
            phase=self.phase,
            lane=self.lane,
            age_minutes=self.age_minutes,
            reason=self.reason,
            stale=self.stale,
        )


def _reason(verdict: "AgentAdmission", phase: str, *, task_pk: int, seated: bool, waiting: bool) -> str:
    if seated:
        return verdict.claim_denied_reason(phase, seated=True, task_pk=task_pk) or "seated, awaiting a runner"
    if waiting:
        return (
            verdict.claim_denied_reason(phase, seated=False, task_pk=task_pk) or "admissible: the next walk admits it"
        )
    return "not claimable now (check for a held checkout)"


def _outwaited(now: datetime, *, created_at: datetime, not_before: datetime | None, stale_after: timedelta) -> bool:
    """A row waits from its creation or from when its park lifted; a row still parked has not begun to wait."""
    return now - max(created_at, not_before or created_at) > stale_after


def read_pending_waits(now: datetime, *, verdict: "AgentAdmission", stale_after: timedelta) -> list[PendingWait]:
    """Every PENDING row in admission order, each with the live reason the next walk would hold it."""
    waiting = set(Task.objects.waiting_for_admission().values_list("pk", flat=True))
    due = _claimable_now_q(now)
    latest_error = TaskAttempt.objects.effective().filter(task_id=OuterRef("pk")).order_by("-pk").values("error")[:1]
    rows = (
        Task.objects.filter(status=Task.Status.PENDING)
        .alias(**admission_priority_annotations())
        .annotate(
            parked_until=Case(When(~due, then=F("not_before"))),
            park_error=Case(When(~due, then=Subquery(latest_error))),
        )
        .order_by(*ADMISSION_ORDER)
        .select_related("ticket")
        .only("pk", "phase", "created_at", "admitted_at", "not_before", "ticket__state", "ticket__extra")
    )
    waits = []
    for task in rows:
        phase = task.phase
        deadline = cast("datetime | None", getattr(task, "parked_until", None))
        created = cast("datetime", task.created_at)
        ticket_wait = task.ticket.work_wait_reason(phase=phase, now=now)
        if deadline:
            reason = f"parked until {deadline.isoformat(timespec='seconds')}"
            error = cast("str | None", getattr(task, "park_error", None))
            if error and error.startswith(PARK_ERROR_PREFIXES):
                reason += f" — {error.partition(': ')[2]}"
        else:
            reason = ticket_wait or _reason(
                verdict,
                phase,
                task_pk=task.pk,
                seated=task.admitted_at is not None and task.admitted_at > now - ADMITTED_INFLIGHT_WINDOW,
                waiting=task.pk in waiting,
            )
        waits.append(
            PendingWait(
                task_pk=task.pk,
                phase=phase,
                lane=str(CheapClass.of(phase) or phase_cost(phase)),
                age_minutes=int((now - created).total_seconds() // 60),
                reason=reason,
                stale=not ticket_wait
                and _outwaited(now, created_at=created, not_before=task.not_before, stale_after=stale_after),
                parked=deadline is not None,
            )
        )
    return waits

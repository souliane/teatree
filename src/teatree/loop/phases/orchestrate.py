"""Plan parallel work using the shared measured count.

WIP presets retain their scheduling posture; fixed lane/overlay/boost targets no
longer size admission. Shipping preparation shares capacity with implementation.
The keystone serialises the merge writes themselves.
"""

import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final

from django.db.models import Q

from teatree.core.admission_priority import ADMISSION_ORDER, admission_claim_order, admission_priority_annotations
from teatree.core.modelkit.due_date import due_now_q
from teatree.core.modelkit.phases import normalize_phase, subagent_for_phase

if TYPE_CHECKING:
    from teatree.core.agent_admission import AgentAdmission
    from teatree.core.models.task import Task

logger = logging.getLogger(__name__)

WIP: Final = "boost"


#: Tasks nearer shipping merge first — a ticket about to land should not
#: wait behind one still in coding. Lower rank merges earlier.
_MERGE_ORDER_RANK: dict[str, int] = {
    "shipping": 0,
    "reviewing": 1,
    "testing": 2,
    "coding": 3,
}


@dataclass(frozen=True, slots=True)
class ManifestEntry:
    task_id: int
    ticket_id: int
    phase: str
    subagent: str
    issue_url: str
    role: str
    overlay: str


@dataclass(slots=True)
class OrchestrationManifest:
    #: The marginal number of rows THIS planner pass admits (``target - in_flight``).
    cap: int
    #: The standing live-worker ceiling the admit-budget sidecar persists for the
    #: live claimer's ``in_flight >= budget`` gate — the pool-refill target. It is
    #: shared by the two phase groups below.
    target: int = 0
    #: The phase split: implementation runs ``write_target`` wide, the merge
    #: lane shares measured capacity; the keystone serialises merge writes.
    write_target: int = 0
    merge_target: int = 0
    entries: list[ManifestEntry] = field(default_factory=list)
    merge_order: list[int] = field(default_factory=list)


def orchestrate_phase(*, claim: bool = False, claimed_by: str = "orchestrate-phase") -> OrchestrationManifest:
    merge_target = merge_lane_target()
    write_target = write_lane_target()
    manifest = OrchestrationManifest(
        cap=0,
        target=write_target,
        write_target=write_target,
        merge_target=merge_target,
    )
    # Expedited work ranks first across both lanes: every fitting expedited task is walked before any ordinary
    # one, so a lower-ranked task of either lane can never take the seat an expedited task needs.
    # Both phase groups share the one measured count, so they are walked as one ranked list (age decides
    # between equal scores, whatever the phase).
    for expedited in (True, False):
        lane = _dispatchable_filter() & (due_now_q("ticket__") if expedited else ~due_now_q("ticket__"))
        _admit_lane(manifest, lane=lane, target=write_target, claim=claim, claimed_by=claimed_by)
    manifest.cap = len(manifest.entries)
    manifest.merge_order = [e.task_id for e in sorted(manifest.entries, key=_merge_rank)]
    return manifest


def merge_lane_target() -> int:
    from teatree.core.admission import measured_runtime

    return measured_runtime.recorded_count()


def write_lane_target() -> int:
    from teatree.core.admission import measured_runtime

    return measured_runtime.recorded_count()


def _admit_lane(
    manifest: OrchestrationManifest,
    *,
    lane: Q,
    target: int,
    claim: bool,
    claimed_by: str,
) -> None:
    """Fill one lane of the manifest up to its own live-worker *target*.

    *lane* is the dispatchable work narrowed to expedited or ordinary tickets; the caller walks the
    expedited work before any ordinary work. Candidates are walked in admission rank order (expedited,
    then stage score, then age) and refused rows are skipped until *target* is filled.

    ``claim=True`` admits each row through the existing claim-next CAS, narrowed to
    that row's pk so the rank order survives; ``claim=False`` plans read-only.
    Fail-open like every other tick phase: a DB-blocked harness or query error
    degrades to whatever was collected so far, never aborting the tick.
    """
    from teatree.core.models.task import Task

    try:
        cap = max(
            0,
            target
            - Task.objects.in_flight_claimed_count(_dispatchable_filter())
            - (len(manifest.entries) if not claim else 0),
        )
        if cap <= 0:
            return
        candidates = (
            Task.objects.filter(status=Task.Status.PENDING)
            .filter(lane)
            .annotate(**admission_priority_annotations())
            .select_related("ticket")
            .order_by(*ADMISSION_ORDER)
        )
        ordered = list(candidates)
        verdict = None if claim else _plan_verdict()
        added = 0
        # A refused row never takes a slot of the plan: walk on until the fitting rows fill it.
        for task in ordered:
            if added >= cap:
                break
            if not claim:
                if (
                    verdict is not None
                    and verdict.claim_denied_reason(task.phase, seated=_seated(task), task_pk=task.pk) is not None
                ):
                    continue
                manifest.entries.append(_entry_for(task))
                added += 1
                continue
            admitted = Task.objects.claim_next_pending(
                claimed_by=claimed_by,
                extra_filter=lane & Q(pk=task.pk),
                ordering=admission_claim_order(),
            )
            if admitted is not None:
                manifest.entries.append(_entry_for(admitted))
                added += 1
    except Exception:
        logger.exception("orchestrate_phase admit sweep failed — degrading to %d entries", len(manifest.entries))


def _plan_verdict() -> "AgentAdmission | None":
    """The admission verdict a read-only plan filters by; it books nothing."""
    from teatree.core.agent_admission import agent_admission_verdict

    try:
        return agent_admission_verdict()
    except Exception:
        logger.debug("plan verdict unreadable", exc_info=True)
        return None


def _seated(task: "Task") -> bool:
    from django.utils import timezone

    from teatree.core.managers_admission import seated_pending_rows

    return seated_pending_rows(type(task).objects.filter(pk=task.pk), timezone.now()).exists()


def _dispatchable_filter() -> Q:
    """The dispatchable-Task filter — the ``Task.dispatchable_q`` SSOT.

    Role/phase pairs with a registered sub-agent AND not under a live external-delivery lease. The planner
    counts in-flight and admits
    through this, and ``loop_dispatch`` gates its live claim on the same count.
    """
    from teatree.core.models.task import Task

    return Task.dispatchable_q()


def _entry_for(task: "Task") -> ManifestEntry:
    ticket = task.ticket
    return ManifestEntry(
        task_id=int(task.pk),
        ticket_id=int(ticket.pk),
        phase=task.phase,
        subagent=subagent_for_phase(ticket.role, task.phase),
        issue_url=ticket.issue_url,
        role=ticket.role,
        overlay=ticket.overlay,
    )


def _merge_rank(entry: ManifestEntry) -> tuple[int, int]:
    return _MERGE_ORDER_RANK.get(normalize_phase(entry.phase), len(_MERGE_ORDER_RANK)), entry.task_id

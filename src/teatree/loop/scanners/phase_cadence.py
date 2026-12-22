"""Shared cadence machinery for the periodic task-queuing scanners.

The ``scanning_news`` / ``architectural_review`` /
``backlog_sweep`` / ``triage_assessor`` / ``provision_smoke`` scanners all queue
ONE phase ``Task`` per cadence window, guarded by a pending/claimed dedupe lock
and a ``Session.started_at``-based last-run clock, anchored at a per-overlay
placeholder ticket. :class:`PhaseCadence` owns that shared machinery — the
in-flight dedupe check, the last-run lookup, the bootstrap/cadence trigger
decision, and the placeholder-ticket task write — so each concrete scanner keeps
only its own signal payload plus any genuine variant (``architectural_review``'s
merge-count trigger, ``triage_assessor``'s survivors filter) as its own code.

The task QUERIES live on the ``Task`` manager
(:meth:`TaskQuerySet.in_flight_for_phase` /
:meth:`TaskQuerySet.last_run_at_for_phase`) — this module is the composition seam
between a scanner and those queries, never a second home for the SQL.

Task and ticket model probes degrade when the app registry is unavailable.
Health-row writes use ``KnownIssue`` directly and are best-effort on a lock timeout, so
a held cadence still returns its ``retry`` signal; every other failure is isolated by
``domain_jobs._run_job`` and reported in the tick.
"""

import datetime as dt
import logging
from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import TYPE_CHECKING, cast

from django.apps import apps
from django.db import transaction

from teatree.core.factory.health_signal import HealthSignal
from teatree.core.forge_url import loop_anchor_description
from teatree.core.modelkit.db_retry import skip_when_locked
from teatree.core.models.known_issue import KnownIssue
from teatree.core.task_dispatch import pending_admission_reason
from teatree.loop.scanners.base import ScanSignal, hours_since

if TYPE_CHECKING:
    from teatree.core.models import Session as _Session
    from teatree.core.models import Task as _Task
    from teatree.core.models import Ticket as _Ticket

logger = logging.getLogger(__name__)

_SECONDS_PER_HOUR = 3600


@dataclass(frozen=True, slots=True)
class PhaseCadence:
    """The once-per-N-hours queue-a-phase-task contract, shared across scanners.

    Constructed per scan from a scanner's ``overlay_name`` / phase constant /
    ``cadence_hours``. Stateless and cheap — a scanner builds one inline rather
    than carrying it as a field, so the scanners stay plain config dataclasses.
    """

    overlay_name: str
    phase: str
    #: A SECOND, different quantity on top of the ``Loop`` row's own timer — the weekly
    #: gate ``arch_review`` checks from its daily row. Zero is the ordinary case: the row
    #: IS the cadence, so a fire that reaches here is due by construction and the trigger
    #: only names WHY (first run, or the row's own slot).
    cadence_hours: int = 0
    health_fingerprint: str = ""
    health_kind: str = "cadence_held"

    @property
    def hold_fingerprint(self) -> str:
        return self.health_fingerprint or f"cadence-held:{self.phase}:{self.overlay_name}"

    def _advisory_write(self) -> AbstractContextManager[None]:
        return skip_when_locked(f"{self.phase} health write for {self.overlay_name}")

    def resolve_hold(self) -> None:
        with self._advisory_write():
            KnownIssue.objects.resolve_fingerprint(self.hold_fingerprint)

    # ``record_health=False`` is for a normal idle return (an empty batch): it must not move the chip.
    def hold(
        self, reason: str, *, kind: str, retry: bool, task_id: int | None = None, record_health: bool = True
    ) -> list[ScanSignal]:
        summary = f"{self.phase} held for {self.overlay_name}: {reason}"
        if record_health:
            with self._advisory_write():
                KnownIssue.objects.record_reactive(
                    HealthSignal(
                        fingerprint=self.hold_fingerprint,
                        severity=KnownIssue.Severity.WARNING,
                        kind=self.health_kind,
                        overlay=self.overlay_name,
                        summary=summary,
                    )
                )
            logger.warning("%s", summary)
        else:
            self.resolve_hold()
            logger.info("%s", summary)
        payload: dict[str, str | bool | int] = {"overlay": self.overlay_name, "reason": reason, "retry": retry}
        if task_id is not None:
            payload["task_id"] = task_id
        return [ScanSignal(kind=kind, summary=summary, payload=payload)]

    def not_due(self, reason: str, *, kind: str, details: dict[str, str] | None = None) -> list[ScanSignal]:
        self.resolve_hold()
        summary = f"{self.phase} not due for {self.overlay_name}: {reason}"
        logger.info("%s", summary)
        return [
            ScanSignal(
                kind=kind,
                summary=summary,
                payload={"overlay": self.overlay_name, "reason": reason, **(details or {})},
            )
        ]

    def gate(self, *, now: dt.datetime, held_kind: str, not_due_kind: str) -> tuple[str | None, list[ScanSignal]]:
        task_model = _task_model()
        if task_model is not None:
            in_flight = task_model.objects.in_flight_for_phase(self.overlay_name, self.phase).first()
            if in_flight is not None:
                if in_flight.admitted_at is None:
                    reason = pending_admission_reason(self.phase) or "task waiting for admission"
                    return None, self.hold(reason, kind=held_kind, retry=True, task_id=in_flight.pk)
                return None, self.not_due("task already in flight", kind=not_due_kind)
        trigger = self.evaluate_trigger(now=now, last_run_at=self.last_run_at())
        if trigger is None:
            return None, self.not_due("cadence has not elapsed", kind=not_due_kind)
        return trigger, []

    def handover(self, task: "_Task | None", queued: ScanSignal, *, held_kind: str) -> list[ScanSignal]:
        if task is None:
            return self.hold("task was not created", kind=held_kind, retry=True)
        task.refresh_from_db(fields=["admitted_at"])
        if task.admitted_at is None:
            reason = pending_admission_reason(self.phase) or "task waiting for admission"
            return self.hold(reason, kind=held_kind, retry=True, task_id=task.pk)
        self.resolve_hold()
        return [queued]

    def in_flight_exists(self) -> bool:
        """True iff a pending/claimed task for this overlay+phase already exists."""
        task_model = _task_model()
        if task_model is None:
            return False
        return task_model.objects.in_flight_for_phase(self.overlay_name, self.phase).exists()

    def last_run_at(self, *, statuses: frozenset[str] | None = None) -> dt.datetime | None:
        """Most recent task's ``Session.started_at``, or ``None`` (bootstrap).

        ``statuses`` narrows to the given ``Task.Status`` set; ``None`` counts a
        task in any status; :meth:`last_completed_run_at` is the cadence clock
        every periodic scanner gates on.
        """
        task_model = _task_model()
        if task_model is None:
            return None
        return task_model.objects.last_run_at_for_phase(self.overlay_name, self.phase, statuses=statuses)

    def last_completed_run_at(self) -> dt.datetime | None:
        """Newest COMPLETED run — the success cadence clock (advances only on a review that ran)."""
        task_model = _task_model()
        if task_model is None:
            return None
        return self.last_run_at(statuses=frozenset({task_model.Status.COMPLETED}))

    def evaluate_trigger(self, *, now: dt.datetime, last_run_at: dt.datetime | None) -> str | None:
        """Return the trigger name (``bootstrap`` / ``cadence``) or ``None``.

        The shared bootstrap+cadence decision. Scanners with an extra trigger
        (``architectural_review``'s merge-count backstop) call this first and add
        their own branch when it returns ``None``.
        """
        if last_run_at is None:
            return "bootstrap"
        if hours_since(last_run_at, now=now) >= self.cadence_hours:
            return "cadence"
        return None

    def queue_task(
        self,
        *,
        placeholder_issue_url: str,
        agent_id: str,
        execution_reason: str,
        subject: str = "",
        log_label: str,
    ) -> "_Task | None":
        """Create a Task + Session row anchored at the per-overlay placeholder ticket.

        The in-flight check is re-run INSIDE the ``transaction.atomic()`` block
        that writes, so a concurrent scanner on a second loop process can't
        double-queue: the caller's own pre-check is a cheap early-out, never the
        guard. A DB error is logged but never raised — losing one tick's queue is
        acceptable; crashing the tick is not. Returns the created ``Task``, or
        ``None`` when a model is unavailable, a task is already in flight, or
        the write fails.
        """
        ticket_model = _ticket_model()
        task_model = _task_model()
        session_model = _session_model()
        if ticket_model is None or task_model is None or session_model is None:
            return None
        from teatree.core.models.ticket_start_record import start_refusal

        try:
            ticket, _created = ticket_model.objects.get_or_create(
                issue_url=placeholder_issue_url,
                defaults={
                    "overlay": self.overlay_name,
                    "role": "author",
                    "short_description": loop_anchor_description(placeholder_issue_url),
                },
            )
            if (held := start_refusal(ticket, phase=self.phase)) is not None:
                logger.info("%s: no %s task: %s", log_label, self.phase, held)
                return None
            with transaction.atomic():
                if self.in_flight_exists():
                    return None
                # Keep the overlay tag current — a placeholder ticket that
                # pre-dates the current wiring (e.g. a legacy overlay name) is
                # re-anchored to the canonical name before it queues.
                if ticket.overlay != self.overlay_name:
                    ticket.overlay = self.overlay_name
                    ticket.save(update_fields=["overlay"])
                session = session_model.objects.create(
                    overlay=self.overlay_name,
                    ticket=ticket,
                    agent_id=agent_id,
                )
                return task_model.objects.create(
                    ticket=ticket,
                    session=session,
                    phase=self.phase,
                    subject=subject,
                    execution_reason=execution_reason,
                )
        except Exception:
            logger.exception("%s: failed to queue %s task", log_label, self.phase)
            return None


def shared_row_gap_hours(loop: str) -> int:
    """Hours a duty sharing *loop*'s row waits between its tasks: one under the row's cadence.

    A wake or a released retry of the shared row then queues no second task inside the window; the next slot still does.
    """
    row = apps.get_model("core", "Loop").objects.filter(name=loop).first()
    seconds = row.cadence_seconds if row is not None else None
    return max(0, (seconds or 0) // _SECONDS_PER_HOUR - 1)


def _ticket_model() -> "type[_Ticket] | None":
    try:
        return cast("type[_Ticket]", apps.get_model("core", "Ticket"))
    except Exception:  # noqa: BLE001 — a probe failure must never break the tick; degrade to no signal
        return None


def _task_model() -> "type[_Task] | None":
    try:
        return cast("type[_Task]", apps.get_model("core", "Task"))
    except Exception:  # noqa: BLE001 — a probe failure must never break the tick; degrade to no signal
        return None


def _session_model() -> "type[_Session] | None":
    try:
        return cast("type[_Session]", apps.get_model("core", "Session"))
    except Exception:  # noqa: BLE001 — a probe failure must never break the tick; degrade to no signal
        return None


__all__ = [
    "PhaseCadence",
    "shared_row_gap_hours",
]

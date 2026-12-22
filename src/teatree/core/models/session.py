import logging
from collections.abc import Iterable
from datetime import datetime
from typing import ClassVar

from django.apps import apps
from django.db import models, transaction
from django.utils import timezone

from teatree.core.managers import SessionManager
from teatree.core.modelkit.phases import CANONICAL_PHASES, normalize_phase
from teatree.core.models.errors import QualityGateError
from teatree.core.models.rubric import Rubric
from teatree.core.models.ticket import Ticket

logger = logging.getLogger(__name__)


class Session(models.Model):
    overlay = models.CharField(max_length=255)
    ticket = models.ForeignKey(Ticket, on_delete=models.CASCADE, related_name="sessions")
    visited_phases = models.JSONField(default=list, blank=True)
    phase_visits = models.JSONField(default=dict, blank=True)
    started_at = models.DateTimeField(auto_now_add=True)
    ended_at = models.DateTimeField(null=True, blank=True)
    agent_id = models.CharField(max_length=255, blank=True)

    objects = SessionManager()

    class Meta:
        db_table = "teatree_session"

    # ``retro`` stays a recordable phase for audit; no gate requires a visit to it.
    _REQUIRED_PHASES: ClassVar[dict[str, list[str]]] = {
        "reviewing": ["testing"],
        "shipping": ["testing", "reviewing"],
        "requesting_review": ["shipping"],
    }

    # ``_REQUIRED_PHASES`` is a second hand-maintained canonical-phase
    # vocabulary, divorced from ``phases.py``. Validate every key and required
    # phase against the canonical set at import so a typo or a future skill
    # spelling that drifts from ``phases.CANONICAL_PHASES`` fails fast here
    # instead of silently making the gate compare against a stale token.
    _GATE_PHASES: ClassVar[frozenset[str]] = frozenset(_REQUIRED_PHASES) | {
        phase for required in _REQUIRED_PHASES.values() for phase in required
    }
    if not _GATE_PHASES <= CANONICAL_PHASES:
        _drift = ", ".join(sorted(_GATE_PHASES - CANONICAL_PHASES))
        _msg = f"_REQUIRED_PHASES drifted from phases.CANONICAL_PHASES: {_drift}"
        raise ImportError(_msg)

    def __str__(self) -> str:
        return str(self.agent_id or f"session-{self.pk}")

    def save(
        self,
        force_insert: bool = False,  # noqa: FBT001, FBT002 — Django's Model.save declares these positionally; keyword-only breaks the override.
        force_update: bool = False,  # noqa: FBT001, FBT002 — Django's Model.save declares these positionally; keyword-only breaks the override.
        using: str | None = None,
        update_fields: Iterable[str] | None = None,
    ) -> None:
        # A blank overlay cannot be told from a row with no recorded overlay, which
        # `overlay_scope_q` admits for EVERY overlay.
        if not self.overlay and self.ticket_id:  # ty: ignore[unresolved-attribute]  # Django FK
            self.overlay = self.ticket.overlay
        super().save(
            force_insert=force_insert,
            force_update=force_update,
            using=using,
            update_fields=update_fields,
        )

    def recording_identity(self, explicit: str = "") -> str:
        """A guaranteed-non-empty attribution identity for a phase visit.

        ``phase_visits`` is an audit trail of who recorded each phase.
        ``visit_phase`` only stamps it when the identity is truthy, so a
        blank ``Session.agent_id`` (the ``Session.objects.create(ticket=…)``
        fallback / coordinator or non-FSM-minted sessions) would otherwise
        leave the audit record empty. Resolution order: explicit caller
        identity → the session's own ``agent_id`` → a deterministic
        non-empty per-session fallback. Never ``""``.
        """
        return explicit.strip() or self.agent_id.strip() or f"session-{self.pk}"

    def visit_phase(self, phase: str, *, agent_id: str = "") -> None:
        """Record a phase visit atomically.

        The read-modify-write of the ``visited_phases`` / ``phase_visits`` JSON columns
        is wrapped in ``transaction.atomic()`` with the row ``select_for_update``-locked
        and **re-read from the locked row** (not the possibly-stale in-memory instance).
        A concurrent writer on the same ``Session`` pk — the live maker ``loop`` session
        and an independent reviewer both recording on the same row — would otherwise
        lose an update: each saves its own stale view and the last writer drops the
        other's phase. The lock serialises the two writers so both phases survive.

        ``phase`` is normalized to its canonical token **here, at the write boundary**.
        The canonical-phase invariant ("``visited_phases`` holds canonical tokens, the
        spelling ``_REQUIRED_PHASES`` is keyed by") is owned by this method, not by
        caller convention. A raw ``review`` stored by one caller would make
        ``_check_phases`` see ``"reviewing" not in ["review"]`` and block shipping.
        """
        canonical = normalize_phase(phase)
        with transaction.atomic():
            locked = type(self).objects.select_for_update().get(pk=self.pk)
            visited = list(locked.visited_phases or [])
            visits = dict(locked.phase_visits or {})

            if canonical not in visited:
                visited.append(canonical)
            if agent_id and canonical not in visits:
                visits[canonical] = {
                    "agent_id": agent_id,
                    "timestamp": timezone.now().isoformat(),
                }

            self.visited_phases = visited
            self.phase_visits = visits
            type(self).objects.filter(pk=self.pk).update(
                visited_phases=visited,
                phase_visits=visits,
            )
        self._seed_phase_rubric(canonical)

    def _seed_phase_rubric(self, phase: str) -> None:
        """Give the ticket the standing criterion for *phase*, so its rubric has content.

        Here because this is the one boundary that owns the canonical phase token — a seed
        keyed on a caller's raw spelling would silently miss. Outside the visit transaction:
        a rubric is a checklist, and failing to add one must never roll back the record that
        the phase was entered.
        """
        ticket = self.ticket
        if ticket is None:
            return
        try:
            Rubric.seed_phase_criterion(ticket, phase)
        except Exception:
            logger.exception("could not seed the %r rubric criterion for ticket %s", phase, ticket.pk)

    def check_gate_across_ticket(self, target_phase: str) -> None:
        """Check required canonical visits across the ticket's sessions.

        Visits may span sessions. Shipping requires testing and reviewing;
        retro remains recordable for audit. This method checks phase membership,
        which cannot replace an actual independent review. The reviewing CLI
        separately checks an explicit, positively identified reviewer and source
        review-context evidence. Verdict,
        rubric and CLEAR boundaries retain their independent-grader contracts.
        """
        visited, _visits = self.ticket.aggregate_phase_records()
        self._check_phases(target_phase, visited)

    def _check_phases(self, target_phase: str, visited: list[str]) -> None:
        """Gate ``target_phase`` against the required canonical phases.

        Stored phase visits are canonicalized at the write boundary and by
        migration 0125. The target may still arrive as a short skill verb.
        """
        canonical_target = normalize_phase(target_phase)
        missing = [phase for phase in self._REQUIRED_PHASES.get(canonical_target, []) if phase not in visited]
        if missing:
            joined = ", ".join(missing)
            msg = f"{canonical_target} requires: {joined}"
            raise QualityGateError(msg)

    def close(self, *, at: datetime | None = None) -> bool:
        """Stamp ``ended_at`` once; ``True`` iff this call was the one that closed it.

        The single writer of ``ended_at`` — the conditional
        ``UPDATE ... WHERE ended_at IS NULL`` makes it idempotent under
        concurrency, so a second closer never re-stamps a session that already
        ended (the first close's timestamp is the truth).
        """
        stamped = at or timezone.now()
        if not type(self).objects.filter(pk=self.pk, ended_at__isnull=True).update(ended_at=stamped):
            return False
        self.ended_at = stamped
        return True

    def close_if_idle(self, *, at: datetime | None = None) -> bool:
        """Close this session once no task it owns is still PENDING/CLAIMED.

        A session minted for a task ends with its last active task, and a phase
        session no task holds (``Ticket.ensure_session``) ends at once. Child tasks
        and in-session sub-agent tasks share the parent's session, hence the
        active-sibling check rather than an unconditional close.
        """
        task_model = apps.get_model("core", "Task")
        if self.tasks.filter(status__in=task_model.Status.active()).exists():  # ty: ignore[unresolved-attribute]
            return False
        return self.close(at=at)

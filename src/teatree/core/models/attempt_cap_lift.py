"""The one guarded writer of an attempt-cap lift: an admin's own answer to a ticket's card, for one phase."""

from dataclasses import dataclass
from typing import TypedDict, cast

from django.utils import timezone

from teatree.config.phase_names import normalize_phase, phase_spellings
from teatree.core.models.acting_admin import acting_admin_for
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.reviewer_identity import is_non_reviewer_role
from teatree.core.models.ticket import Ticket
from teatree.core.repair_loop import ADMIN_LIFT_KEY, max_phase_iterations


class AttemptCapLiftError(ValueError):
    """A lift was refused before anything was written."""


class AdminLiftRecord(TypedDict):
    """One stored lift row under ``ADMIN_LIFT_KEY``: its phases, its ceiling, and who allowed it on which card."""

    phases: list[str]
    ceiling: int
    extra_attempts: int
    admin: str
    at: str
    card: int


@dataclass(frozen=True, slots=True)
class AdminLift:
    phase: str
    ceiling: int
    extra_attempts: int
    admin: str
    at: str
    card: int


def grant_lift(
    ticket: Ticket, phase: str, *, card: DeferredQuestion, spent: int, extra_attempts: int | None = None
) -> AdminLift:
    """Record that the admin who answered *card* allows *extra_attempts* more of *phase* beyond the *spent* ones.

    The default is one more round (the global cap). Nothing is reset: the spent attempts stay counted.
    """
    if not card.answered_by_an_admin:
        msg = f"card #{card.pk} has no admin's own answer, so the cap of ticket {ticket.pk} stays where it is"
        raise AttemptCapLiftError(msg)
    admin = acting_admin_for(card)
    if not admin or is_non_reviewer_role(admin):
        msg = f"{admin or 'an unnamed answerer'} is not an admin; an agent can never lift the cap of ticket {ticket.pk}"
        raise AttemptCapLiftError(msg)
    if ticket.state in ticket.inactive_states():
        msg = f"ticket {ticket.pk} is {ticket.state}, so there is no attempt left to allow"
        raise AttemptCapLiftError(msg)
    if any(lift.card == card.pk for lift in admin_lifts(ticket, phase)):
        msg = f"card #{card.pk} already lifted {phase!r} on ticket {ticket.pk}; another lift needs another answer"
        raise AttemptCapLiftError(msg)
    extra = max_phase_iterations() if extra_attempts is None else extra_attempts
    if extra < 1:
        msg = f"a lift allows at least one more attempt, not {extra}"
        raise AttemptCapLiftError(msg)
    canonical = normalize_phase(phase)
    record: AdminLiftRecord = {
        "phases": sorted({canonical, *phase_spellings(canonical)}),
        "ceiling": spent + extra,
        "extra_attempts": extra,
        "admin": admin,
        "at": timezone.now().isoformat(timespec="seconds"),
        "card": card.pk,
    }
    ticket.merge_extra(append_to_lists={ADMIN_LIFT_KEY: [record]})
    return _lift(record, canonical)


def admin_lifts(ticket: Ticket, phase: str) -> list[AdminLift]:
    """The lifts recorded for *phase* of *ticket*, oldest first, for display; the cap itself is read by the leaf."""
    canonical = normalize_phase(phase)
    return [
        _lift(cast("AdminLiftRecord", record), canonical)
        for record in (ticket.extra or {}).get(ADMIN_LIFT_KEY) or []
        if isinstance(record, dict) and canonical in (record.get("phases") or [])
    ]


def _lift(record: AdminLiftRecord, phase: str) -> AdminLift:
    return AdminLift(
        phase=phase,
        ceiling=int(str(record["ceiling"])),
        extra_attempts=int(str(record["extra_attempts"])),
        admin=str(record["admin"]),
        at=str(record["at"]),
        card=int(str(record["card"])),
    )

"""The one pre-start verdict of a ticket: what the check before asking found, read by every card and task creation.

The check runs as a ``ticket_assessing`` agent run (:mod:`teatree.core.intake.ticket_assessment`) before a card asks
to start or carry on a ticket's work, and as the in-process judge of :mod:`teatree.agents.ticket_wanted` when work
starts with no card. Both store here, keyed by the digest of the facts they read, so the check runs again only
when those facts moved. UNKNOWN and BLOCKED never refuse: the card says so and an admin decides.
A not-wanted verdict always leaves a context entry; an admin's ``ticket expedite`` or a yes on the card overrules it.
"""

import logging
from dataclasses import asdict, dataclass, field, replace
from typing import cast

from django.db import transaction
from django.db.models import F, Q

from teatree.core.modelkit.gate_registry import get_resolver
from teatree.core.modelkit.phases import CARD_SERVING_PHASES
from teatree.core.models.task import Task
from teatree.core.models.ticket import Ticket
from teatree.core.models.transition import TicketPriorityChange

logger = logging.getLogger(__name__)

WORK = "WORK"
UNKNOWN = "UNKNOWN"
BLOCKED = "BLOCKED"
VERDICTS = (
    WORK,
    "ALREADY_DONE",
    "SUPERSEDED",
    "DEPRECATED",
    "DUPLICATE_OF",
    "CONSOLIDATE_INTO",
    "WAIT_FOR",
    BLOCKED,
    UNKNOWN,
)
PROCEEDS = frozenset({WORK, UNKNOWN, BLOCKED})
SUPERSEDING = frozenset({"ALREADY_DONE", "SUPERSEDED", "DEPRECATED", "DUPLICATE_OF"})
MAY_HIDE_WORK = frozenset({"ALREADY_DONE", "SUPERSEDED"})
ALREADY_DONE = "ALREADY_DONE"
#: The verdicts that say the issue went away: only a closed issue bears them out.
CLOSED_ISSUE_VERDICTS = frozenset({"SUPERSEDED", "DEPRECATED"})
#: The verdicts that say the work is not needed here, and those that say it must wait.
NOT_NEEDED = frozenset({*SUPERSEDING, "CONSOLIDATE_INTO"})
WAITS = frozenset({"WAIT_FOR", BLOCKED})
_STORED_KEY = "wanted_verdict"
COMPLETION_PROOF_VERSION = 3
#: The answers of the "ticket not wanted?" card, read back verbatim by its applier.
LEAVE_PARKED = "Leave it parked"
WORK_ANYWAY = "Work on it anyway"


@dataclass(frozen=True, slots=True)
class WantedVerdict:
    verdict: str
    target: str = ""
    reason: str = ""
    evidence: tuple[str, ...] = field(default_factory=tuple)
    key: str = ""
    still_needed: str = ""
    done: tuple[str, ...] = ()
    missing: tuple[str, ...] = ()
    blockers: tuple[str, ...] = ()
    unchecked: tuple[str, ...] = ()
    failed: bool = False
    overruled_by: str = ""
    #: Whether code confirmed the claim against the forge's structured facts; only a confirmed verdict holds work back.
    confirmed: bool = True
    proof_repositories: tuple[str, ...] | None = None
    default_branch_proof: bool = False

    @property
    def label(self) -> str:
        return f"{self.verdict} {self.target}".strip()

    @property
    def in_words(self) -> str:
        """The verdict as an owner reads it, with no code: ``ALREADY_DONE`` is "already done"."""
        return self.verdict.replace("_", " ").lower()


def is_judged(ticket: Ticket) -> bool:
    """Whether the pre-start step applies: an author ticket, never the standing conversation."""
    return ticket.role == Ticket.Role.AUTHOR and not ticket.is_standing_conversation()


def _texts(row: dict[str, object], name: str) -> tuple[str, ...]:
    items = row.get(name, ())
    return tuple(str(item) for item in items) if isinstance(items, list | tuple) else ()


def _still_delivered(ticket: Ticket) -> bool:
    try:
        return bool(get_resolver("current_default_delivery")(ticket))
    except Exception:
        logger.warning("The default-branch delivery of ticket %s could not be rechecked", ticket.pk, exc_info=True)
        return False


def stored_verdict(ticket: Ticket) -> WantedVerdict | None:
    extra = ticket.extra if isinstance(ticket.extra, dict) else {}
    row = extra.get(_STORED_KEY)
    if not isinstance(row, dict) or row.get("verdict") not in VERDICTS:
        return None
    repositories = row.get("proof_repositories")
    default_proof = row.get("default_branch_proof") is True
    legacy_done = row["verdict"] == ALREADY_DONE and (
        row.get("proof_version") != COMPLETION_PROOF_VERSION
        or not isinstance(repositories, list)
        or set(repositories) != set(ticket.repos or [])
        or (default_proof and not _still_delivered(ticket))
    )
    return WantedVerdict(
        verdict=str(row["verdict"]),
        target=str(row.get("target", "")),
        reason=str(row.get("reason", "")),
        evidence=_texts(row, "evidence"),
        key="" if legacy_done else str(row.get("key", "")),
        still_needed=str(row.get("still_needed", "")),
        done=_texts(row, "done"),
        missing=_texts(row, "missing"),
        blockers=_texts(row, "blockers"),
        unchecked=_texts(row, "unchecked"),
        failed=bool(row.get("failed")),
        overruled_by=str(row.get("overruled_by", "")),
        proof_repositories=tuple(repositories) if isinstance(repositories, list) else None,
        default_branch_proof=default_proof,
        confirmed=not legacy_done and bool(row.get("confirmed", True)),
    )


def _store(ticket: Ticket, verdict: WantedVerdict) -> None:
    with transaction.atomic():
        locked = Ticket.objects.select_for_update().get(pk=ticket.pk)
        extra = dict(locked.extra) if isinstance(locked.extra, dict) else {}
        row = asdict(verdict)
        if verdict.verdict == ALREADY_DONE and verdict.proof_repositories is not None:
            row["proof_repositories"] = list(verdict.proof_repositories)
            row["proof_version"] = COMPLETION_PROOF_VERSION
        extra[_STORED_KEY] = row
        locked.extra = extra
        locked.save(update_fields=["extra"])
    ticket.extra = extra


def record_verdict(ticket: Ticket, verdict: WantedVerdict) -> WantedVerdict:
    """Store *verdict* under its key, re-reading ``extra`` under the row lock so no concurrent key is lost.

    An undecided or failed check is stored too, so the same facts are not checked again on every pass. An admin's
    overrule of the same verdict carries over, so a check of moved facts never asks them again what they decided.
    The verdict as stored is returned.
    """
    earlier = stored_verdict(Ticket.objects.get(pk=ticket.pk))
    if earlier is not None and earlier.overruled_by and earlier.verdict == verdict.verdict and not verdict.overruled_by:
        verdict = replace(verdict, overruled_by=earlier.overruled_by)
    _store(ticket, verdict)
    if verdict.verdict not in PROCEEDS and verdict.confirmed and not verdict.overruled_by:
        evidence = ", ".join(verdict.evidence) or "none named"
        ticket.append_context(
            f"pre-start check: {verdict.label}. Reason: {verdict.reason}. Evidence: {evidence}. "
            f"No task starts until an admin overrules it with `ticket expedite {ticket.pk}`, then a planning task."
        )
    return verdict


def overrule(ticket: Ticket, *, by: str) -> None:
    """An admin chose to go on after reading the verdict on a card: it no longer refuses work on these facts."""
    if (verdict := stored_verdict(ticket)) is not None and verdict.verdict not in PROCEEDS:
        _store(ticket, replace(verdict, overruled_by=by or "admin"))


def forget_checked_facts(ticket: Ticket) -> None:
    """Make the next check judge again even when the ticket's own facts read the same."""
    if (verdict := stored_verdict(ticket)) is not None:
        _store(ticket, replace(verdict, key=""))


def refusing_verdict(ticket: Ticket) -> WantedVerdict | None:
    """The stored verdict when it holds the ticket's work back: not wanted, confirmed, not overruled by an admin."""
    if not is_judged(ticket):
        return None
    verdict = stored_verdict(ticket)
    holds = verdict is not None and verdict.verdict not in PROCEEDS and verdict.confirmed and not verdict.overruled_by
    return verdict if holds and not ticket.admin_expedited() else None


def superseding_verdict_q() -> Q:
    other_verdict = Q(extra__wanted_verdict__verdict__in=sorted(SUPERSEDING - {ALREADY_DONE}))
    current_done = Q(
        extra__wanted_verdict__verdict=ALREADY_DONE,
        extra__wanted_verdict__proof_version=COMPLETION_PROOF_VERSION,
        extra__wanted_verdict__proof_repositories__contains=F("repos"),
        extra__wanted_verdict__proof_repositories__contained_by=F("repos"),
    )
    tree_proof = Q(extra__wanted_verdict__default_branch_proof=True)
    candidates = Ticket.objects.filter(current_done & tree_proof, tasks__status__in=Task.Status.active()).distinct()
    verified = [row.pk for row in candidates if refusing_verdict(row) is not None]
    proven_done = current_done & (Q(extra__wanted_verdict__default_branch_proof=False) | Q(pk__in=verified))
    not_overruled = Q(extra__wanted_verdict__overruled_by="") | Q(extra__wanted_verdict__overruled_by__isnull=True)
    confirmed = Q(extra__wanted_verdict__confirmed=True) | Q(extra__wanted_verdict__confirmed__isnull=True)
    admin_expedited = Q(pk__in=TicketPriorityChange.objects.admin_expedited_ticket_ids())
    return ~admin_expedited & not_overruled & confirmed & (other_verdict | proven_done)


def wanted_refusal(ticket: Ticket, *, phase: str = "") -> str | None:
    """Why no *phase* task may start on *ticket*; ``None`` when wanted, undecided, overruled or serving a card."""
    if phase in CARD_SERVING_PHASES or (verdict := refusing_verdict(ticket)) is None:
        return None
    if verdict.verdict in SUPERSEDING:
        return cast("str | None", get_resolver("superseded_reason")(ticket, phase=phase))
    return (
        f"ticket {ticket.pk} is not wanted: {verdict.label} ({verdict.reason}). "
        f"The pre-start check decided it; an admin's `ticket expedite {ticket.pk}` overrules it."
    )


__all__ = [
    "ALREADY_DONE",
    "BLOCKED",
    "CLOSED_ISSUE_VERDICTS",
    "MAY_HIDE_WORK",
    "NOT_NEEDED",
    "PROCEEDS",
    "SUPERSEDING",
    "UNKNOWN",
    "VERDICTS",
    "WAITS",
    "WORK",
    "WantedVerdict",
    "forget_checked_facts",
    "is_judged",
    "overrule",
    "record_verdict",
    "refusing_verdict",
    "stored_verdict",
    "superseding_verdict_q",
    "wanted_refusal",
]

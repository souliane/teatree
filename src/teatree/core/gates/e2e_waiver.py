"""The one home of an e2e waiver: the owner's card that asks for it, and the recorder of who waived which head."""

import hashlib
import logging
from dataclasses import dataclass

from django.core.exceptions import ImproperlyConfigured

from teatree.core.gates.dod_gate import override_reason, record_override
from teatree.core.gates.gate_escape_request import request_owner_escape
from teatree.core.modelkit.card_subject import CardSubject
from teatree.core.modelkit.escape_scope import EscapeScope
from teatree.core.modelkit.owner_action import OwnerActionKind, action_marker, read_action
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.e2e_bypass import E2EBypassApproval
from teatree.core.models.gate_escape import GateEscape
from teatree.core.models.question_subject import subject_ticket
from teatree.core.models.ticket import Ticket
from teatree.core.models.ticket_e2e_heads import e2e_bypass_heads, heads_a_ship_waits_to_open
from teatree.core.overlay_loader import get_overlay
from teatree.git_sha import is_full_git_sha

logger = logging.getLogger(__name__)
#: Skipping the browser tests switches a safety gate off, so the owner's approval rides that gate's card.
_OWNER_GATE = "gate_bypass"
_ASKER = "e2e_mandatory"
CARD_PREFIX = "e2e-waiver:"
_MAX_TICKET_PK = 2**63 - 1


def waiver_marker(ticket: Ticket, head: str) -> str:
    return f"{CARD_PREFIX}{ticket.pk}:{head.strip().lower()}"


def bound_waiver(row: DeferredQuestion) -> tuple[Ticket, str] | None:
    if (action := read_action(row.evidence)) and action["kind"] == OwnerActionKind.ESCAPE:
        scope = EscapeScope(**action["scope"])
        if scope.gate != _OWNER_GATE or not is_full_git_sha(scope.head) or action["target"] != scope.gate:
            return None
        prefix, _, pk = scope.subject.partition(":")
        if prefix != "ticket" or not pk.isdecimal() or len(pk) > len(str(_MAX_TICKET_PK)) or int(pk) > _MAX_TICKET_PK:
            return None
        ticket = Ticket.objects.filter(pk=pk).first()
        if (
            ticket is not None
            and row.dedupe_marker == action_marker(action)
            and action["binding"] == scope.binding() == e2e_waiver_scope(ticket, scope.head).binding()
        ):
            return ticket, scope.head
        return None
    if not row.dedupe_marker.startswith(CARD_PREFIX) or (ticket := subject_ticket(row)) is None:
        return None
    about = CardSubject.from_evidence(row.evidence.get("about")) if isinstance(row.evidence, dict) else None
    head = about.head.strip().lower() if about is not None else ""
    return (ticket, head) if is_full_git_sha(head) and row.dedupe_marker == waiver_marker(ticket, head) else None


@dataclass(frozen=True, slots=True)
class WaiverHead:
    stale: str = ""
    unread: bool = False

    @property
    def current(self) -> bool:
        return not self.stale and not self.unread


def read_waiver_head(ticket: Ticket, head: str) -> WaiverHead:
    """Whether a waiver at *head* still applies: stale with its reason, unread when a scoped checkout is unreadable."""
    if ticket.state in Ticket.finished_states():
        return WaiverHead(stale=f"the subject ticket is {ticket.state}")
    heads = e2e_bypass_heads(ticket, require_complete=True) or heads_a_ship_waits_to_open(ticket)
    if not heads:
        return WaiverHead(unread=True)
    if head not in heads:
        return WaiverHead(stale="the ticket's checkouts have moved past the commit this waiver names")
    return WaiverHead()


def record_e2e_waiver(ticket: Ticket, head: str, *, approver: str, reason: str) -> bool | None:
    """Record a waiver at a current head. False means stale, and None means the scoped checkout read is incomplete."""
    head = head.strip().lower()
    reading = read_waiver_head(ticket, head)
    if reading.stale:
        logger.warning("E2E waiver for ticket %s at %s: %s; nothing recorded", ticket.pk, head, reading.stale)
        return False
    if reading.unread:
        return None
    _record(ticket, head, approver=approver, reason=reason)
    return True


def _record(ticket: Ticket, head: str, *, approver: str, reason: str) -> None:
    override = (ticket.extra or {}).get("dod_e2e_override") or {}
    if not override_reason(ticket) or override.get("head"):
        record_override(ticket, reason, approver, head=head)
    if not E2EBypassApproval.has_unconsumed(ticket, head):
        E2EBypassApproval.record(ticket=ticket, head_sha=head, approver_id=approver)


def overlay_accepts_a_waiver(ticket: Ticket) -> bool:
    try:
        return get_overlay(ticket.overlay or None).e2e_bypass_allowed()
    except ImproperlyConfigured:
        return True


def e2e_waiver_scope(ticket: Ticket, head: str, why: str = "") -> EscapeScope:
    head = head.strip().lower()
    ticket_url = ticket.issue_url or f"ticket {ticket.pk}"
    return EscapeScope(
        gate=_OWNER_GATE,
        reason=f"Skip the end-to-end tests once for commit {head[:12]} of {ticket_url}. {why}".strip(),
        actor=_ASKER,
        subject=f"ticket:{ticket.pk}",
        head=head,
        action_digest=hashlib.sha256(waiver_marker(ticket, head).encode()).hexdigest(),
        session_id=_ASKER,
        call_id=head,
    )


def ask_owner_for_e2e_waiver(ticket: Ticket, head: str, why: str = "") -> DeferredQuestion | None:
    """Raise the owner's card for skipping the e2e at *head*; ``None`` when that card was already answered."""
    try:
        return request_owner_escape(e2e_waiver_scope(ticket, head, why))
    except ValueError:
        return None


def take_owner_e2e_waiver(ticket: Ticket, head: str) -> bool:
    """Turn the owner's approval of the card for *head* into that head's recorded waiver, once."""
    head = head.strip().lower()
    if not head or not overlay_accepts_a_waiver(ticket) or not read_waiver_head(ticket, head).current:
        return False
    escape = GateEscape.objects.consume_human(e2e_waiver_scope(ticket, head))
    if escape is None:
        return False
    by = escape.issuer_id
    reason = f"{by} approved skipping the e2e once at {head[:12]} on gate escape {escape.pk}"
    try:
        _record(ticket, head, approver=by, reason=reason)
    except Exception:
        GateEscape.objects.release_human(escape)
        raise
    return True

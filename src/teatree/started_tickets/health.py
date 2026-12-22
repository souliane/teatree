"""Health signals for a review that stopped with no one told: a reported blocker, a halt card the owner never got."""

import datetime as dt

from django.db import DatabaseError
from django.db.models import Q
from django.utils import timezone

from teatree.brief_fencing.untrusted_text import fence
from teatree.core.factory.health_signal import HealthSignal
from teatree.core.modelkit.ticket_card_title import shown_ticket_title
from teatree.core.models import Ticket
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.notify_question_drains import owner_quiet_now
from teatree.core.ref_render import render_ref
from teatree.loop.owner_card_composer import RESOLVER_ID
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.started_tickets import asks, phases
from teatree.started_tickets.blocker import BLOCKER_KEY, Blocker

UNDELIVERED_AFTER = dt.timedelta(minutes=10)
_REASONS_CAP = 240
_BLOCKER_KIND = "review_blocker"
_UNDELIVERED_KIND = "undelivered_halt_card"


def blocker_signals() -> list[HealthSignal]:
    try:
        blocked = Ticket.objects.filter(extra__has_key=BLOCKER_KEY).order_by("pk")
        return [_blocker_signal(ticket, blocker) for ticket in blocked if (blocker := _standing(ticket)) is not None]
    except DatabaseError as exc:
        return [_unreadable(_BLOCKER_KIND, "review blockers", exc)]


def undelivered_halt_signals() -> list[HealthSignal]:
    try:
        cards = DeferredQuestion.objects.filter(
            Q(dismissed_at__isnull=True) | Q(audits__action="dismissed", audits__resolver_id=RESOLVER_ID),
            dedupe_marker__startswith=asks.ASK_PREFIX,
            answered_at__isnull=True,
            slack_ts="",
        ).distinct()
        return [signal for card in cards.order_by("pk") if (signal := _undelivered_signal(card)) is not None]
    except DatabaseError as exc:
        return [_unreadable(_UNDELIVERED_KIND, "undelivered halt cards", exc)]


def _standing(ticket: Ticket) -> Blocker | None:
    blocker = Blocker.read(ticket)
    return blocker if blocker is not None and blocker.stands(ticket) else None


def _blocker_signal(ticket: Ticket, blocker: Blocker) -> HealthSignal:
    return HealthSignal(
        fingerprint=f"review-blocker:{ticket.pk}:{blocker.fingerprint}",
        severity="warning",
        kind=_BLOCKER_KIND,
        overlay=FACTORY_OVERLAY,
        evidence_url=ticket.issue_url,
        summary=(
            f"{ticket_ref(ticket)} stopped at {blocker.phase} on a venue limit that repeated. "
            "No retry is queued and the owner was not asked. Once the venue is fixed, the coordinator schedules "
            f"the review again with {_lever(ticket, blocker.phase)}.\n"
            f"{fence('the reviewer reasons', '; '.join(blocker.reasons), cap=_REASONS_CAP)}"
        ),
    )


def _undelivered_signal(card: DeferredQuestion) -> HealthSignal | None:
    ask = asks.parse_ask(card)
    if ask is None or ask.kind is not asks.AskKind.HALT:
        return None
    ticket = Ticket.objects.filter(pk=ask.ticket_pk, role=Ticket.Role.AUTHOR).first()
    if ticket is None or ticket.tasks.filter(created_at__gt=card.created_at).exists():
        return None
    phase, why = phases.implied_phase(ticket), _undelivered_cause(card)
    if phase is None or why is None:
        return None
    return HealthSignal(
        fingerprint=f"undelivered-halt-card:{card.pk}",
        severity="warning",
        kind=_UNDELIVERED_KIND,
        overlay=FACTORY_OVERLAY,
        evidence_url=ticket.issue_url,
        summary=(
            f"Halt card #{card.pk} for {ticket_ref(ticket)} {why}, so the owner never saw it and the ticket stays "
            f"stopped. The coordinator can restart it now with {_lever(ticket, phase)}."
        ),
    )


def _undelivered_cause(card: DeferredQuestion) -> str | None:
    if card.dismissed_at is not None:
        return "was dropped by the card composer"
    if card.audience == DeferredQuestion.Audience.INTERNAL:
        return "is withheld from the owner"
    if timezone.now() - card.created_at >= UNDELIVERED_AFTER and not owner_quiet_now():
        return "is still pending and was never posted"
    return None


def ticket_ref(ticket: Ticket) -> str:
    title = shown_ticket_title(ticket.card_description, ticket.extra, url=ticket.issue_url)
    return render_ref(f"ticket {ticket.pk}", title=title, url=ticket.issue_url)


def _lever(ticket: Ticket, phase: str) -> str:
    return f'`t3 teatree tasks create {ticket.pk} --phase {phase} --reason "<why>"`'


def _unreadable(kind: str, watching: str, exc: DatabaseError) -> HealthSignal:
    return HealthSignal(
        fingerprint=f"factory-{kind}-unreadable",
        severity="warning",
        kind=kind,
        overlay=FACTORY_OVERLAY,
        summary=f"the table behind {watching} could not be read, so {watching} are not being watched ({exc})",
    )

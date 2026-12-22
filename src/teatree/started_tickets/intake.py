"""Started work with no next step goes before new intake; a ticket something is moving fills an intake slot."""

import logging
from collections.abc import Iterator
from dataclasses import dataclass, field

from django.db.models import Q, QuerySet

from teatree.core.forge_url import is_loop_anchor_url
from teatree.core.intake.budget import seat_name, ticket_progressing
from teatree.core.models import ImplementedIssueMarker, Ticket
from teatree.request_cache import cached_per_request
from teatree.started_tickets import shipping_hold
from teatree.started_tickets.verdict import (
    POST_MERGE,
    Context,
    Unclassifiable,
    Verdict,
    classify_or_skip,
    started_tickets,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class IntakeAssessment:
    """Why intake may claim nothing new (``reason``), who fills the slots, and what was left out of the count."""

    reason: str = ""
    holders: tuple[str, ...] = ()
    parked: int = 0
    moves_on_first: tuple[str, ...] = ()
    unexplained: int = 0
    unclaimed: tuple[int, ...] = ()
    unmoved: int = 0

    @property
    def holds(self) -> bool:
        return bool(self.reason)


@dataclass(frozen=True, slots=True)
class ParkedTickets:
    """Tickets nothing is moving; a claim marker of one, or of a finished or held ticket, fills no slot.

    A claim is matched by its ticket or its issue URL.
    """

    issue_urls: frozenset[str] = frozenset()
    ticket_ids: frozenset[int] = frozenset()

    def unparked(self, markers: QuerySet[ImplementedIssueMarker]) -> QuerySet[ImplementedIssueMarker]:
        inactive = Ticket.objects.filter(state__in=Ticket.inactive_states()).exclude(issue_url="")
        return markers.exclude(
            Q(issue_url__in=self.issue_urls)
            | Q(ticket_id__in=self.ticket_ids)
            | Q(ticket__state__in=Ticket.inactive_states())
            | Q(issue_url__in=inactive.values("issue_url"))
        )


@dataclass(slots=True)
class _Tally:
    held: dict[str, Ticket | None] = field(default_factory=dict)
    claimed: set[str] = field(default_factory=set)
    parked: dict[str, None] = field(default_factory=dict)
    parked_ids: set[int] = field(default_factory=set)
    unmoved: dict[str, None] = field(default_factory=dict)
    moves_on_first: dict[str, None] = field(default_factory=dict)
    unexplained: int = 0

    @property
    def waiting_on_a_person(self) -> int:
        return len(self.parked.keys() - self.held.keys())

    @property
    def with_nothing_queued(self) -> int:
        return len((self.unmoved.keys() | self.moves_on_first.keys()) - self.held.keys())

    def count(self, ticket: Ticket, verdict: Verdict | None, *, unexplained: bool) -> None:
        seat = seat_name(ticket)
        if fills_a_slot(ticket, verdict):
            self.held[seat] = ticket
            return
        self.parked_ids.add(ticket.pk)
        on_person = verdict is not None and verdict.on_person
        (self.parked if on_person else self.unmoved)[seat] = None
        if unexplained:
            self.moves_on_first[seat] = None

    def count_claims(self, markers: QuerySet[ImplementedIssueMarker]) -> None:
        parked = ParkedTickets(frozenset(self.parked.keys() | self.unmoved.keys()), frozenset(self.parked_ids))
        self.claimed = set(parked.unparked(markers).values_list("issue_url", flat=True))
        for url in self.claimed:
            self.held.setdefault(url)

    def result(self, reason: str = "") -> IntakeAssessment:
        return IntakeAssessment(
            reason,
            tuple(self.held),
            self.waiting_on_a_person,
            moves_on_first=tuple(self.moves_on_first),
            unexplained=self.unexplained,
            unclaimed=tuple(t.pk for seat, t in self.held.items() if t is not None and seat not in self.claimed),
            unmoved=self.with_nothing_queued,
        )

    def slots_reason(self, limit: int) -> str:
        reason = f"{len(self.held)} started ticket(s) or claims hold the {limit} intake slot(s)"
        left_out = [
            f"{count} {why}"
            for count, why in (
                (self.waiting_on_a_person, "waiting on a person"),
                (self.with_nothing_queued, "with no task queued and no open merge request"),
            )
            if count
        ]
        return f"{reason}; not counted: {', '.join(left_out)}" if left_out else reason

    def moves_on_first_reason(self) -> str:
        return (
            f"{len(self.moves_on_first)} started ticket(s) have no task queued and no open question, "
            "and move on before new intake"
        )


def fills_a_slot(ticket: Ticket, verdict: Verdict | None) -> bool:
    """Whether something will move *ticket*: a task, an open merge request or the settle pass, no wait on a person."""
    if verdict is not None and verdict.on_person:
        return False
    return ticket_progressing(ticket) or bool(shipping_hold.Held.of(ticket))


def _live_authors() -> Iterator[Ticket]:
    """Started author tickets with work of their own; a loop's anchor row is its schedule, never factory work."""
    return (
        t
        for t in started_tickets()
        if t.role == Ticket.Role.AUTHOR and t.state not in POST_MERGE and not is_loop_anchor_url(t.issue_url)
    )


def assess(overlay: str, limit: int) -> IntakeAssessment:
    """Count owned work against the slot limit and report what recovery owes an action; ``""`` spans every overlay."""
    ctx = Context.build()
    tally = _Tally()
    for ticket in _live_authors():
        verdict = classify_or_skip(ticket, ctx)
        local = not overlay or ticket.overlay == overlay
        if isinstance(verdict, Unclassifiable):
            tally.unexplained += 1
            if local:
                tally.moves_on_first[seat_name(ticket)] = None
            continue
        unexplained = verdict is not None and verdict.unexplained(ctx.now)
        if unexplained:
            tally.unexplained += 1
        if local:
            tally.count(ticket, verdict, unexplained=bool(unexplained and verdict and not verdict.renewed))
    in_flight = ImplementedIssueMarker.objects.exclude(state__in=ImplementedIssueMarker.State.terminal())
    if overlay:
        in_flight = in_flight.filter(overlay=overlay)
    tally.count_claims(in_flight)
    if tally.moves_on_first:
        return tally.result(tally.moves_on_first_reason())
    if limit <= 0 or len(tally.held) < limit:
        return tally.result()
    return tally.result(tally.slots_reason(limit))


def parked_tickets() -> ParkedTickets:
    ctx = Context.build()
    classified = ((ticket, classify_or_skip(ticket, ctx)) for ticket in _live_authors() if ticket.issue_url)
    parked = [
        ticket
        for ticket, verdict in classified
        if not isinstance(verdict, Unclassifiable) and not fills_a_slot(ticket, verdict)
    ]
    return ParkedTickets(frozenset(t.issue_url for t in parked), frozenset(t.pk for t in parked))


@cached_per_request
def _card_assessment(overlay: str, limit: int) -> IntakeAssessment:
    return assess(overlay, limit)


def start_card_priority(overlay: str, limit: int) -> tuple[str, ...]:
    return _card_assessment(overlay, limit).moves_on_first


def free_seats(overlay: str, limit: int) -> int:
    """Unoccupied seats in the overlay. An uncapped overlay considers one start at a time."""
    return max(0, limit - len(_card_assessment(overlay, limit).holders)) if limit > 0 else 1


def unclaimed_holders(overlay: str, limit: int) -> list[Ticket]:
    """The started tickets holding a seat with no claim marker behind it, which the claim budget must count too."""
    return list(Ticket.objects.filter(pk__in=assess(overlay, limit).unclaimed).order_by("pk"))


def started_work_holds_intake(overlay: str, limit: int) -> str:
    """Why intake must claim nothing new, or ``""`` when it may."""
    reason = assess(overlay, limit).reason
    if reason:
        logger.info("Issue intake holds: %s", reason)
    return reason

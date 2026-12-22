"""Whether a halted attempt's venue-limit history says the same limit came back, which the factory reports itself."""

from teatree.started_tickets import phases, venue_limits
from teatree.started_tickets.verdict import Anchor, Verdict


def repeated(verdict: Verdict) -> bool:
    anchor = Anchor.read(verdict.ticket)
    return venue_limits.repeated(
        phases.phase_attempts(verdict.ticket, verdict.phase, since=anchor.at if anchor else None)
    )

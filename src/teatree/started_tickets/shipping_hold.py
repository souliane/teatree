"""Which tickets are held after a no-diff review, and when a rowless ticket is due for another placement read."""

import datetime as dt
from dataclasses import dataclass

from teatree.core.models import Ticket
from teatree.core.models.shipping_hold import held_author_tickets

HELD_KEY = "shipping_hold"
CHECKED_KEY = "placement_checked_at"
CHECK_EVERY = dt.timedelta(minutes=15)
NO_ROW = "no worktree row"


@dataclass(frozen=True, slots=True)
class Held:
    reason: str
    skipped: str = ""

    @classmethod
    def of(cls, ticket: Ticket) -> "Held | None":
        raw = (ticket.extra or {}).get(HELD_KEY)
        if not isinstance(raw, dict):
            return None
        return cls(str(raw.get("reason", "")), str(raw.get("skipped", "")))


def ticket_name(ticket: Ticket) -> str:
    return ticket.issue_url or f"ticket {ticket.pk}"


def due_for_check(ticket: Ticket, now: dt.datetime) -> bool:
    last = str((ticket.extra or {}).get(CHECKED_KEY, ""))
    return not last or now - dt.datetime.fromisoformat(last) >= CHECK_EVERY


def held_tickets() -> list[tuple[Ticket, Held]]:
    return [(ticket, held) for ticket in held_author_tickets().order_by("pk") if (held := Held.of(ticket)) is not None]

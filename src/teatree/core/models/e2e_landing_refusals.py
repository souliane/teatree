"""The landing check's reading of a refused e2e: a stack that did not come up, or a test login it was refused."""

from typing import TYPE_CHECKING

from django.utils.dateparse import parse_datetime

from teatree.core.models.e2e_blocked_outside import (
    LOGIN_CAUSE,
    STACK_CAUSE,
    block_key,
    blocked_entry_at,
    blocked_records,
    recorded_entry,
)
from teatree.core.models.e2e_checkout_inputs import published_request_at
from teatree.core.models.ticket_checkouts import open_merge_requests

if TYPE_CHECKING:
    from collections.abc import Iterable
    from datetime import datetime

    from teatree.core.models.ticket import Ticket


def stack_refused_head(
    ticket: "Ticket", heads: "Iterable[str]", since: "datetime | None", *, request_id: int = 0
) -> str:
    """The one of *heads* a stack refusal was recorded at, at or after *since*, or ``""``; the cause stays there."""
    records = blocked_records(ticket)
    for head in heads:
        entry = recorded_entry(records, block_key(head, request_id)) or recorded_entry(records, block_key(head))
        if entry is None or entry["cause"] != STACK_CAUSE:
            continue
        recorded = parse_datetime(entry.get("recorded", ""))
        if since is None or (recorded is not None and recorded >= since):
            return head
    return ""


def login_refused_at(ticket: "Ticket", heads: "Iterable[str]", *, request_id: int = 0) -> bool:
    if not blocked_records(ticket):
        return False
    requests = list(open_merge_requests(ticket).values_list("pk", flat=True))
    if len(requests) == 1 and request_id in {0, requests[0]}:
        return any(_login_refused_on_only_request(ticket, head, requests[0]) for head in heads)
    return request_id in requests and any(
        (entry := blocked_entry_at(ticket, head, request_id=request_id)) is not None and entry["cause"] == LOGIN_CAUSE
        for head in heads
    )


def _login_refused_on_only_request(ticket: "Ticket", head: str, request_id: int) -> bool:
    if entry := blocked_entry_at(ticket, head, request_id=request_id):
        return entry["cause"] == LOGIN_CAUSE
    legacy = recorded_entry(blocked_records(ticket), block_key(head))
    return bool(
        legacy
        and legacy["cause"] == LOGIN_CAUSE
        and legacy.get("noted")
        and published_request_at(ticket, head, request_id=request_id) is not None
    )

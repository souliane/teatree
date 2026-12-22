"""The persisted shapes of a ticket's recorded wait, and of what a ticket set aside restores."""

from typing import NotRequired, TypedDict


class TicketWait(TypedDict):
    reason: str
    until: str
    set_at: str
    set_by: str
    #: Set on a wait renewed at its lapse: when the first wait of the run began.
    first_set_at: NotRequired[str]


class TicketHold(TypedDict):
    reason: str
    by: str
    at: str


class RecoveryRead(TypedDict):
    step: str
    task: int
    attempts: int
    reason: str


class TicketSetAsideExtra(TypedDict, total=False):
    factory_started_ticket_anchor: dict[str, str]
    ignored_from: str
    owed_recovery_read: RecoveryRead
    held_from: str
    hold: TicketHold

from datetime import datetime
from typing import TypedDict


class TicketSiblingFields(TypedDict, total=False):
    """Ticket columns that tracker sync writes atomically with extra via merge_extra."""

    state: str
    repos: list[str]
    variant: str
    short_description: str
    recorded_wait_deadline: datetime | None

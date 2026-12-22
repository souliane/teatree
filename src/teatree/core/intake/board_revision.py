"""The intake revision a board publication reserves, and whether a ticket's stored issue detail is current."""

from dataclasses import dataclass
from typing import TYPE_CHECKING, Final, Self, cast

from django.apps import apps
from django.db import transaction

from teatree.core.modelkit.advisory_lock import advisory_transaction_lock
from teatree.core.modelkit.due_date import DUE_DATE, DUE_DATE_REVISION

if TYPE_CHECKING:
    from teatree.core.models.loop_lease import LoopLease
    from teatree.core.models.ticket import Ticket
    from teatree.core.models.types import TicketExtra

ISSUE_DETAIL_REVISION: Final = "issue_detail_revision"


@dataclass(frozen=True, slots=True)
class BoardPublication:
    fence: "LoopLease"

    @classmethod
    def lock(cls, overlay: str) -> Self:
        key = f"assignment-board:{overlay}"
        advisory_transaction_lock(key)
        lease_model = cast("type[LoopLease]", apps.get_model("core", "LoopLease"))
        fence, _ = lease_model.objects.get_or_create(name=key)
        return cls(fence)

    def reserve(self) -> int:
        counter, _ = type(self.fence).objects.get_or_create(name=f"revision:{self.fence.name}")
        counter.generation = max(counter.generation, self.fence.generation) + 1
        counter.save(update_fields=["generation"])
        return counter.generation

    def advance(self, revision: int) -> bool:
        if revision <= self.fence.generation:
            return False
        self.fence.generation = revision
        self.fence.save(update_fields=["generation"])
        return True

    def is_current(self, revision: object) -> bool:
        return type(revision) is int and revision > 0 and revision == self.fence.generation

    def accepts_detail(self, ticket: "Ticket", revision: int) -> bool:
        return revision > self.fence.generation and confirms_issue_detail(ticket, revision)


def reserve_intake_revision(overlay: str) -> int:
    with transaction.atomic():
        return BoardPublication.lock(overlay).reserve()


def _read_revision(ticket: "Ticket", key: str) -> int:
    value = (ticket.extra or {}).get(key)
    return value if type(value) is int else 0


def confirms_issue_detail(ticket: "Ticket", revision: int) -> bool:
    return revision >= max(_read_revision(ticket, ISSUE_DETAIL_REVISION), _read_revision(ticket, DUE_DATE_REVISION))


def snapshot_ticket_fields(ticket: "Ticket", fields: "TicketExtra", revision: int) -> "TicketExtra":
    if revision >= _read_revision(ticket, DUE_DATE_REVISION) or DUE_DATE not in fields:
        return fields
    fields = fields.copy()
    fields.pop(DUE_DATE)
    return fields

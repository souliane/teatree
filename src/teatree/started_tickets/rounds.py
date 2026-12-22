"""Halted phases that had their one automatic re-run, counted since an admin last answered."""

from dataclasses import dataclass
from typing import TYPE_CHECKING, TypedDict, cast

from django.utils import timezone

from teatree.core.modelkit.phases import normalize_phase
from teatree.core.models import Ticket
from teatree.core.models.types import validated_ticket_extra

if TYPE_CHECKING:
    from teatree.core.models.types import TicketExtra

ROUNDS_KEY = "factory_started_ticket_rounds"
_RESETS_KEY = "factory_started_ticket_round_resets"


class Round(TypedDict):
    phase: str
    anchor_pk: int
    at: str


@dataclass(frozen=True, slots=True)
class Rounds:
    ticket: Ticket
    phase: str

    @property
    def history(self) -> list[Round]:
        return [row for row in (self.ticket.extra or {}).get(ROUNDS_KEY, []) if row["phase"] == self.phase]

    def contains(self, anchor_pk: int) -> bool:
        return any(row["anchor_pk"] == anchor_pk for row in self.history)

    def rerun_spent(self) -> bool:
        """The phase had its one automatic re-run since an admin last answered for it."""
        reset = (self.ticket.extra or {}).get(_RESETS_KEY, {}).get(self.phase, "")
        return any(row["at"] > reset for row in self.history)

    def record(self, anchor_pk: int) -> None:
        if not self.contains(anchor_pk):
            self.ticket.merge_extra(
                append_to_lists={
                    ROUNDS_KEY: [{"phase": self.phase, "anchor_pk": anchor_pk, "at": timezone.now().isoformat()}]
                }
            )

    def reset(self) -> None:
        self.ticket.merge_extra(merge_into_dicts={_RESETS_KEY: {self.phase: timezone.now().isoformat()}})

    @classmethod
    def of(cls, ticket: Ticket, phase: str) -> "Rounds":
        return cls(ticket, normalize_phase(phase))


def validated_extra(raw: dict | None) -> "TicketExtra":
    raw = raw or {}
    history = {key: value for key, value in raw.items() if key.startswith("factory_started_ticket_")}
    core = validated_ticket_extra({key: value for key, value in raw.items() if key not in history})
    return cast("TicketExtra", {**core, **history})

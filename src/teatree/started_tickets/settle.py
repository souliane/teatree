"""Register held and rowless tickets' checkouts out of the transition's lock; core's settle pass decides holds.

A write is a row lock the sweep takes, so one happens only for a ticket the sweep acts on: a refused adoption is
read at most once every ``CHECK_EVERY``, and a ticket with nothing to adopt is read by every sweep and written by none.
"""

import datetime as dt
import logging
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, cast

from teatree.core.models import Ticket
from teatree.loop.tick_budget import pass_spent
from teatree.paths import data_dir_root
from teatree.started_tickets import adoption, phases
from teatree.started_tickets.shipping_hold import CHECK_EVERY, CHECKED_KEY, NO_ROW, due_for_check, held_tickets
from teatree.started_tickets.verdict import rowless_author_tickets
from teatree.started_tickets.window import error_action, run_in_window
from teatree.started_tickets.workspace import Workspace

if TYPE_CHECKING:
    from teatree.core.models.types import TicketExtra

logger = logging.getLogger(__name__)

LIVE_STATES = tuple(phases.STATE_PHASE)
_LAST_RUN_NAME = "started-ticket-settler.last-run"


@dataclass(frozen=True, slots=True)
class Settled:
    ticket: Ticket
    kind: str
    reason: str
    action: str


class Settler:
    def __init__(self, *, now: dt.datetime, dry_run: bool) -> None:
        self.now = now
        self.dry_run = dry_run
        self._workspaces: dict[str, Workspace] = {}

    def overdue(self) -> bool:
        """Whether no run has reached every ticket for ``CHECK_EVERY``, so this one runs first, unbudgeted."""
        try:
            last = dt.datetime.fromisoformat(_last_run().read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            self._stamp()
            return False
        return self.now - last >= CHECK_EVERY

    def run(self, skip: set[int], *, budgeted: bool = True) -> list[Settled]:
        if not budgeted:
            self._stamp()  # first, so a run that dies cannot keep the walk from every later pass
        held = {ticket.pk: (ticket, marker) for ticket, marker in held_tickets()}
        tickets = {ticket.pk: ticket for ticket in rowless_author_tickets(LIVE_STATES)}
        tickets.update({pk: ticket for pk, (ticket, _) in held.items()})
        settled: list[Settled] = []
        for pk in sorted(tickets.keys() - skip):
            if budgeted and pass_spent():
                return settled
            outcome = self._settle(tickets[pk], ("held", held[pk][1].reason) if pk in held else ("rowless", NO_ROW))
            if outcome is not None:
                settled.append(outcome)
        self._stamp()
        return settled

    def _stamp(self) -> None:
        if self.dry_run:
            return
        target = _last_run()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(self.now.isoformat(), encoding="utf-8")

    def _workspace(self, overlay: str) -> Workspace:
        if overlay not in self._workspaces:
            self._workspaces[overlay] = Workspace.scan(overlay)
        return self._workspaces[overlay]

    def _settle(self, ticket: Ticket, kind: tuple[str, str]) -> Settled | None:
        """``None`` for a ticket with nothing to report: the doctor line already names it."""
        if ticket.active_wait(self.now) or (not self.dry_run and not due_for_check(ticket, self.now)):
            return None
        try:
            notes = self._place(ticket)
        except Exception as exc:
            logger.exception("Placing ticket %s failed", ticket.pk)
            return Settled(ticket, *kind, error_action(exc))
        return Settled(ticket, *kind, _placement_action(notes)) if notes else None

    def _place(self, ticket: Ticket) -> list[str]:
        planned = adoption.plan(ticket, self._workspace(ticket.overlay))
        return [*planned.notes, *self._adopt(ticket, planned)]

    def _adopt(self, ticket: Ticket, planned: adoption.AdoptionPlan) -> list[str]:
        if not planned.checkouts:
            return []
        if self.dry_run:
            return [f"would adopt {', '.join(str(checkout.path) for checkout in planned.checkouts)}"]
        return self._in_window(
            ticket, lambda locked: self._adopt_locked(locked, planned), adoption.read_git_before_adopting(planned)
        )

    def _adopt_locked(self, ticket: Ticket, planned: adoption.AdoptionPlan) -> list[str]:
        notes = adoption.adopt(ticket, planned)
        if not any(note.startswith("adopted") for note in notes):
            ticket.merge_extra(set_keys=cast("TicketExtra", {CHECKED_KEY: self.now.isoformat()}))
        return notes

    @staticmethod
    def _in_window(
        ticket: Ticket, write: Callable[[Ticket], list[str]], preflight: AbstractContextManager[None]
    ) -> list[str]:
        def write_locked() -> list[str]:
            return write(Ticket.objects.select_for_update().get(pk=ticket.pk))  # select-for-update: caller-atomic

        return run_in_window(
            write_locked,
            lambda text: [text],
            "Writing for ticket %s failed",
            ticket.pk,
            preflight=preflight,
        )


def _last_run() -> Path:
    return data_dir_root() / _LAST_RUN_NAME


def _placement_action(notes: list[str]) -> str:
    """An adoption is an action the sweep counts; anything else, a refusal included, is not."""
    text = "; ".join(note.removeprefix("none: ") for note in notes)
    return text if any(note.startswith("adopted") for note in notes) else f"none: {text}"

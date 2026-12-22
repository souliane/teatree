"""Decisions about an issue: intake, triage, disposition, intake notice, factory presence and a description edit."""

import difflib
from typing import TYPE_CHECKING

from teatree.core.issue_description import description_digest, tickets_of_issue, written_by_the_factory
from teatree.loop.scanners.base import ScanSignal
from teatree.loop.scanners.event_handler_types import EventHandler
from teatree.loop.scanners.event_reactions.loops import (
    BACKLOG_SWEEP_LOOP,
    HOUSEKEEPING_LOOP,
    ISSUE_IMPLEMENTER_LOOP,
    TICKETS_LOOP,
    wake,
)
from teatree.loop.scanners.event_reactions.subject import issue_text

if TYPE_CHECKING:
    from teatree.core.models.incoming_event import IncomingEvent

INTAKE_LOOPS = (ISSUE_IMPLEMENTER_LOOP, BACKLOG_SWEEP_LOOP, TICKETS_LOOP)
MAX_DIFF_CHARS = 4000


def feed_intake(event: "IncomingEvent") -> list[ScanSignal]:
    """An issue change brings intake and the disposition walks forward; a paused loop stays paused at its own tick."""
    for loop in INTAKE_LOOPS:
        wake(event, loop)
    return []


def _words_for_the_run(url: str, edit: object) -> str:
    """What the run is told: the changed lines when the delivery carries both texts and they fit, else where to look."""
    if (
        isinstance(edit, dict)
        and isinstance(before := edit.get("previous"), str)
        and isinstance(after := edit.get("current"), str)
    ):
        changed = "\n".join(
            difflib.unified_diff(before.splitlines(), after.splitlines(), "before", "after", lineterm="", n=1)
        )
        if changed and len(changed) <= MAX_DIFF_CHARS:
            from teatree.core.intake.untrusted_fence import fenced

            lines = fenced("issue description", changed)
            return f"The description of {url} changed while you worked. The changed lines:\n{lines}"
    return f"The description of {url} changed while you worked; read it again at that address before you go on."


def steer_run_on_description_edit(event: "IncomingEvent") -> list[ScanSignal]:
    """A description nobody here wrote reaches the run of its ticket; the first sight of one is only remembered.

    Work already admitted takes a change only from an admin or somebody who may write to the repository; any other
    change is held for an admin, and the run is told to go on with the text it was admitted with.
    """
    if (found := issue_text(event)) is None:
        return []
    url, edit, digest = found.url, found.edit, description_digest(found.description)
    from teatree.core.issue_writes.held_description import editor_may_change_the_work, hold_description
    from teatree.core.models import Ticket
    from teatree.loop.ticket_steer import steer_ticket_run

    for ticket in tickets_of_issue(url):
        known = ticket.extra.get("issue_description_sha")
        if known == digest or written_by_the_factory(ticket, digest):
            continue
        changed, command_id = known is not None or edit is not None, f"forge:{event.idempotency_key}"
        if changed and ticket.state != Ticket.State.NOT_STARTED:
            if ticket.extra.get("issue_description_held_sha") == digest and not event.actor:
                continue
            if not editor_may_change_the_work(ticket, forge=event.source, editor=event.actor):
                previous = edit.get("previous") if isinstance(edit, dict) else None
                words = hold_description(
                    ticket, digest=digest, previous=previous if isinstance(previous, str) else None
                )
                steer_ticket_run(ticket, words, command_id=command_id)
                if f"[{command_id}]" not in ticket.context:
                    ticket.append_context(f"[{command_id}] {words}")
                continue
        if changed:
            steer_ticket_run(ticket, _words_for_the_run(url, edit), command_id=command_id)
        ticket.merge_extra(set_keys={"issue_description_sha": digest}, pop_keys=["issue_description_held_sha"])
    return []


#: Gated on the always-on housekeeping loop, so an issue event never waits unsettled behind a paused implementer.
ISSUE_FEEDS_INTAKE = EventHandler(source="gitlab", event_name="issue", loop=HOUSEKEEPING_LOOP, handle=feed_intake)

DESCRIPTION_EDIT_STEERS_RUN = EventHandler(
    source="gitlab",
    event_name="issue",
    actions=frozenset({"update"}),
    loop=HOUSEKEEPING_LOOP,
    handle=steer_run_on_description_edit,
)

REACTIONS: tuple[EventHandler, ...] = (ISSUE_FEEDS_INTAKE, DESCRIPTION_EDIT_STEERS_RUN)

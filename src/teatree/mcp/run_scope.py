"""What one run may act on: its own task and its ticket's references, asked by the bridge and the in-process server."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol


class _NamedTicket(Protocol):
    pk: int
    issue_number: str
    issue_url: str
    repo_namespaced_key: str


def ticket_references(ticket: _NamedTicket) -> tuple[str, ...]:
    references = (str(ticket.pk), ticket.issue_number, ticket.issue_url, ticket.repo_namespaced_key)
    return tuple(reference for reference in references if reference)


@dataclass(frozen=True, slots=True)
class RunOwn:
    task_id: int
    ticket_pk: int | None
    #: What the run's ticket is called; a bare issue number is among them, and is another ticket's row number too.
    ticket_refs: frozenset[str] = frozenset()
    phase: str = ""

    def owns_task(self, ref: str) -> bool:
        return ref == str(self.task_id)

    def ticket_named(self, ref: str) -> str:
        """The unambiguous name of the run's own ticket when *ref* names it, else ``""``.

        A bare number a run gives is its ticket's row or its issue number; every command reads it as a row number, so
        the row number is what the command is given.
        """
        if self.ticket_pk is not None and ref in {str(self.ticket_pk), *self.ticket_refs}:
            return str(self.ticket_pk) if ref.isdecimal() else ref
        return ""

    def is_ticket(self, pk: int) -> bool:
        return self.ticket_pk is not None and pk == self.ticket_pk


@dataclass(frozen=True, slots=True)
class BridgedRun:
    """One admitted run's connection to the worker's one MCP server: everything its own server process used to be.

    *environment* is the bridge's, with the grant's; *mailbox* holds the run's own mailbox names, empty without one.
    """

    task_id: int
    serve_flags: tuple[str, ...]
    environment: Mapping[str, str]
    mailbox: Mapping[str, str]
    checkout: Path
    still_granted: Callable[[], bool]

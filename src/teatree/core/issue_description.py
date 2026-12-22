"""The one writer of an issue description, which remembers what it wrote so its own edit is never read as someone's."""

import hashlib
from typing import TYPE_CHECKING

from teatree.core.models import Ticket
from teatree.types import RawAPIDict
from teatree.utils.url_slug import issue_url_forms

if TYPE_CHECKING:
    from teatree.core.backend_protocols import CodeHostBackend


RECENT_WRITES_KEPT = 8
WRITTEN_DIGESTS_KEY = "issue_description_written_shas"


def description_digest(text: str) -> str:
    return hashlib.sha256(text.replace("\r\n", "\n").strip().encode()).hexdigest()


def tickets_of_issue(issue_url: str) -> "list[Ticket]":
    return list(Ticket.objects.filter(issue_url__in=issue_url_forms(issue_url)))


def written_by_the_factory(ticket: Ticket, digest: str) -> bool:
    return digest in (ticket.extra.get(WRITTEN_DIGESTS_KEY) or [])


def accept_description(ticket: Ticket, digest: str) -> str:
    """Take the held text *digest* in, or ``""`` when another change is held by now."""
    if ticket.extra.get("issue_description_held_sha") != digest:
        return ""
    ticket.merge_extra(set_keys={"issue_description_sha": digest}, pop_keys=["issue_description_held_sha"])
    ticket.append_context(
        f"An admin accepted the changed description of {ticket.issue_url}: read it again and work from it."
    )
    return f"The changed description of {ticket.issue_url} counts for the work."


def _remember_write(ticket: Ticket, digest: str) -> None:
    ticket.merge_extra(set_keys={"issue_description_sha": digest}, append_to_lists={WRITTEN_DIGESTS_KEY: [digest]})
    written = ticket.extra[WRITTEN_DIGESTS_KEY]
    if len(written) > RECENT_WRITES_KEPT:
        ticket.merge_extra(set_keys={WRITTEN_DIGESTS_KEY: written[-RECENT_WRITES_KEPT:]})


def _restore(ticket: Ticket, *, sha: str | None, written: list[str]) -> None:
    if sha is None:
        ticket.merge_extra(pop_keys=["issue_description_sha"], set_keys={WRITTEN_DIGESTS_KEY: written})
    else:
        ticket.merge_extra(set_keys={"issue_description_sha": sha, WRITTEN_DIGESTS_KEY: written})


def write_issue_description(host: "CodeHostBackend", *, issue_url: str, body: str) -> RawAPIDict:
    """Write *body* as the description of *issue_url*; its digest is stored first, as the event can outrun us.

    A write the forge refuses, by raising or by an ``error`` answer, gives the digest back.
    """
    digest = description_digest(body)
    stored = [
        (ticket, ticket.extra.get("issue_description_sha"), list(ticket.extra.get(WRITTEN_DIGESTS_KEY) or []))
        for ticket in tickets_of_issue(issue_url)
    ]
    for ticket, _, _ in stored:
        _remember_write(ticket, digest)
    refused = True
    try:
        result = host.update_issue(issue_url=issue_url, body=body)
        refused = bool(result.get("error"))
    finally:
        if refused:
            for ticket, sha, written in stored:
                _restore(ticket, sha=sha, written=written)
    return result

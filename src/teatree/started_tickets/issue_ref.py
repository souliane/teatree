"""Which forge host, project and number a ticket's issue URL names."""

from dataclasses import dataclass

from teatree.core.models import Ticket
from teatree.loop.scanners.forge_readback import issue_number
from teatree.utils.git_remote import host_from_remote
from teatree.utils.url_slug import project_slug_from_ref


@dataclass(frozen=True, slots=True)
class IssueRef:
    host: str
    slug: str
    number: str

    @classmethod
    def of(cls, ticket: Ticket) -> "IssueRef | None":
        host = host_from_remote(ticket.issue_url)
        slug = project_slug_from_ref(ticket.issue_url)
        return cls(host, slug, ticket.ticket_number) if host and slug else None


def issue_label(issue_url: str) -> str:
    return f"{project_slug_from_ref(issue_url).rpartition('/')[2]}#{issue_number(issue_url)}"

"""The line of a merge request's description that names its ticket's issue; a merge settles the ticket by it."""

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING
from urllib.parse import urlparse

from teatree.core.gates.issue_coverage import holds_on_issue
from teatree.core.gates.privacy_gate import remote_is_proven_private
from teatree.utils.close_keywords import mentions_issue, namespace_is_banned
from teatree.utils.git_remote import host_from_remote, slug_from_remote
from teatree.utils.pr_ref import PrRef
from teatree.utils.url_slug import slug_from_issue_or_pr_url

if TYPE_CHECKING:
    from teatree.core.models.ticket import Ticket

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class IssueLine:
    """How a description sent to the repository at *remote* names an issue, and whether its merge may close it."""

    remote: str
    closes: bool
    #: The namespaces whose descriptions carry no closing line.
    banned: list[str]

    def added_to(self, description: str, ticket: "Ticket") -> str:
        """*description*, with a last line naming *ticket*'s issue unless a line of it already does."""
        request = PrRef(slug_from_remote(self.remote), 0, host=host_from_remote(self.remote))
        named = mentions_issue(description, issue_url=ticket.issue_url, request=request)
        if named or not holds_on_issue(ticket) or not (line := self._line(ticket.issue_url, request)):
            return description
        return f"{description.rstrip()}\n\n{line}"

    def _line(self, issue_url: str, request: PrRef) -> str:
        number = f"#{issue_url.rstrip('/').rsplit('/', 1)[-1]}"
        if not mentions_issue(number, issue_url=issue_url, request=request):
            return "" if self._would_reveal(issue_url) else f"Relates to {issue_url}"
        closes = self.closes and not namespace_is_banned(request.slug, self.banned)
        return f"Fixes {number}" if closes else f"Relates to {number}"

    def _would_reveal(self, issue_url: str) -> bool:
        """A private repository's issue is not named where the forge does not prove the readers' repository private."""
        address = urlparse(issue_url)
        issues = f"{address.scheme}://{address.netloc}/{slug_from_issue_or_pr_url(address.path)}"
        if not remote_is_proven_private(issues) or remote_is_proven_private(self.remote):
            return False
        logger.warning("The merge request's text leaves out its issue: the issue's repository is private")
        return True

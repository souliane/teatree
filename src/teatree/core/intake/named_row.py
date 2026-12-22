"""Whether a ticket already stands for a URL, so a loop that may not open rows still serves it."""

from teatree.core.models import PullRequest, Ticket
from teatree.utils.url_slug import pr_ref_from_url


def row_is_named(url: str) -> bool:
    """A row is keyed on *url*, or a ticket that delivers the pull request it names owns it."""
    if Ticket.objects.filter(issue_url=url).exists():
        return True
    ref = pr_ref_from_url(url)
    return ref is not None and PullRequest.objects.owning_ticket(slug=ref.slug, pr_id=ref.pr_id, pr_url=url) is not None

"""Put a PR on a ticket's ledger — the sweep refuses an own PR no ticket owns."""

from teatree.core.models import PullRequest, Ticket


def own_pr(slug: str, pr_id: int, *, overlay: str = "teatree") -> PullRequest:
    ticket, _ = Ticket.objects.get_or_create(
        overlay=overlay,
        issue_url=f"https://gitlab.com/{slug}/-/issues/1",
        defaults={"short_description": "Show the delivery date on the summary page"},
    )
    row, _ = PullRequest.objects.get_or_create(
        url=f"https://gitlab.com/{slug}/-/merge_requests/{pr_id}",
        defaults={"ticket": ticket, "overlay": overlay, "repo": slug, "iid": str(pr_id)},
    )
    return row

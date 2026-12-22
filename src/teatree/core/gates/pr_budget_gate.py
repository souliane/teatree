"""Per-(repo, ticket) open-PR budget gate — at most one open PR per repo per ticket.

The check runs at every ``host.create_pr`` call site so no route can bypass it:
``ShipExecutor._refusal_before_outward_write`` (the ship pipeline — the interactive
``pr create`` async worker AND the autonomous loop's task-driven ship both converge
here) and ``_ensure_pr.create_or_defer_pr`` (the orphan-branch ``ensure-pr`` path).
Both reach their verdict BEFORE the push, so a refused ship leaves neither an orphan
remote branch nor the PR the pre-push ``ensure-pr`` hook would have opened for it.

The budget is :data:`MAX_OPEN_PRS_PER_REPO_PER_TICKET`, so the one-ticket-one-PR
discipline holds for every overlay.

Exactness caveat: ``PullRequest`` rows are upserted by the manual-PR reconciler,
which can lag a just-opened PR by a tick. The count therefore UNIONS the FK rows
with ``ticket.extra["pr_url_by_branch"]`` (written synchronously by the ship
executor), so a second ``pr create`` fired before reconciliation still sees the
first PR.

Fleet-safety Stage 3: even the synchronous local index only sees PRs THIS fleet
instance opened. A SIBLING instance's PR stays invisible until its own reconciler
imports it a tick later — the window in which two instances each open a PR for one
ticket. When a caller supplies the repo's code host, ``check_pr_budget`` adds a
live forge read (:mod:`pr_budget_forge`) as the authoritative third source, unioned
with the local set (deduped by URL). It fails OPEN — a forge outage degrades to the
local-only count so shipping is never wholesale-blocked.
"""

import logging
from typing import TYPE_CHECKING

from teatree.core.gates.pr_budget_forge import cached_forge_open_pr_urls_for_ticket
from teatree.core.models import PullRequest, Ticket
from teatree.utils.pr_branch_index import records_pr_url
from teatree.utils.url_slug import pr_ref_from_url

if TYPE_CHECKING:
    from teatree.core.backend_protocols import CodeHostBackend

logger = logging.getLogger(__name__)

MAX_OPEN_PRS_PER_REPO_PER_TICKET = 1


class PrBudgetExceededError(RuntimeError):
    """Refusal raised when opening another PR would breach the (repo, ticket) budget."""


def open_pr_urls_for_repo(ticket: Ticket, repo_slug: str) -> set[str]:
    """Return the distinct live PR URLs for exactly ``(ticket, repo_slug)``.

    Two sources are unioned (deduped by URL): the ticket's live
    ``PullRequest`` rows in *repo_slug*, and any ``extra["pr_url_by_branch"]``
    URL whose parsed repo slug is *repo_slug* — the synchronously-written index
    that catches a PR the FK reconciler has not yet upserted.
    """
    rows = dict(PullRequest.objects.filter(ticket=ticket, repo=repo_slug).values_list("url", "state"))
    settled = {PullRequest.State.MERGED, PullRequest.State.CLOSED}
    urls = {url for url, state in rows.items() if state not in settled}
    extra = ticket.extra if isinstance(ticket.extra, dict) else {}
    by_branch = extra.get("pr_url_by_branch")
    if isinstance(by_branch, dict):
        for url in by_branch.values():
            if not isinstance(url, str):
                continue
            ref = pr_ref_from_url(url)
            if ref is not None and ref.slug == repo_slug and rows.get(url) not in settled:
                urls.add(url)
    return urls


def count_open_prs_for_repo(ticket: Ticket, repo_slug: str) -> int:
    """Count the distinct live PR URLs for exactly ``(ticket, repo_slug)``."""
    return len(open_pr_urls_for_repo(ticket, repo_slug))


def check_pr_budget(
    ticket: Ticket,
    repo_slug: str,
    *,
    limit: int = MAX_OPEN_PRS_PER_REPO_PER_TICKET,
    host: "CodeHostBackend | None" = None,
    shipping_branch: str = "",
) -> None:
    """Refuse the impending PR when ``(ticket, repo_slug)`` is at its open-PR budget.

    When the count of open PRs for exactly this ``(ticket, repo_slug)`` already
    meets or exceeds *limit*, raise :class:`PrBudgetExceededError` naming the
    offending PR URLs. Passing *limit* explicitly is the test seam.

    A recorded URL or unverified retry marker for *shipping_branch* is excluded after unioning the sources,
    since retrying that branch adopts its existing PR. Other branches remain counted.

    When *host* is supplied (the repo's code host), a live forge read is unioned
    with the local set as the authoritative third source so a sibling fleet
    instance's just-opened PR is counted before the local reconciler imports it
    (fleet-safety Stage 3). Deduped by URL, so a PR the local DB already counts is
    never double-counted. Fails OPEN: a forge error degrades to the local-only
    count, keeping shipping unblocked.
    """
    urls = open_pr_urls_for_repo(ticket, repo_slug)
    if host is not None:
        forge_urls = cached_forge_open_pr_urls_for_ticket(ticket, repo_slug, host=host)
        if forge_urls is None:
            logger.info(
                "PR-budget forge backstop unavailable for ticket %s in %r; using local-only count",
                ticket.ticket_number or ticket.pk,
                repo_slug,
            )
        else:
            urls |= forge_urls
    extra = ticket.extra if isinstance(ticket.extra, dict) else {}
    if shipping_branch:
        for key in ("pr_url_by_branch", "unverified_pr_by_branch"):
            by_branch = extra.get(key)
            for url in tuple(urls):
                if records_pr_url(by_branch, shipping_branch, url):
                    urls.discard(url)
    if len(urls) < limit:
        return
    reference = ticket.ticket_number or str(ticket.pk)
    offending = "\n  - ".join(sorted(urls))
    msg = (
        f"PR budget spent: a ticket may hold {limit} open PR(s) per repo, and ticket {reference} already has "
        f"{len(urls)} open PR(s) in {repo_slug!r}:\n  - {offending}\n"
        "Merge or close an existing PR."
    )
    raise PrBudgetExceededError(msg)

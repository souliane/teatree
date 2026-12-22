"""Adopt the PR a ship already recorded for its branch instead of opening a second one."""

from typing import TYPE_CHECKING

from teatree.core.merge.pr_create_verify import verify_pr_exists
from teatree.core.merge.pr_url_record import record_pr_url
from teatree.core.runners.base import RunnerResult
from teatree.utils.git_remote_ops import configured_remote_url
from teatree.utils.pr_branch_index import branch_requests, has_branch_requests, repository_branch_key

if TYPE_CHECKING:
    from teatree.core.backend_protocols import CodeHostBackend
    from teatree.core.models.ticket import Ticket
    from teatree.core.models.types import TicketExtra

SHIP_HINT_KEYS = ("pr_title_override", "ship_invoking_branch")


def adopt_recorded_pr_url(
    ticket: "Ticket", host: "CodeHostBackend", extra: "TicketExtra", branch: str, *, repo_path: str
) -> RunnerResult | None:
    """Adopt a live request for this repository and branch, preserving settled requests as history."""
    if not has_branch_requests(extra):
        return None
    repository_url = configured_remote_url(repo_path)
    if not repository_branch_key(repository_url, branch):
        return None
    recorded, pending = branch_requests(extra, branch, repository_url=repository_url)
    waiting = None
    for url in dict.fromkeys(filter(None, (recorded, pending))):
        read = verify_pr_exists(host, url)
        if read.is_open:
            if url == pending:
                record_pr_url(ticket, url, branch, pop_keys=SHIP_HINT_KEYS)
            return RunnerResult(ok=True, detail=url)
        if url == recorded and not read.confirmed:
            waiting = RunnerResult(
                ok=False, detail=f"cannot confirm recorded request {url}: {read.reason}", retryable=True
            )
    return waiting

"""Whether a branch's own merge request merged: a push of it then only re-creates the branch the merge closed."""

from teatree.cleanup_proof import live_remote
from teatree.core.models import PullRequest, Ticket
from teatree.core.models.ticket_ledger import was_reopened_over_url
from teatree.core.review.mr_text_refresh import open_pr_url
from teatree.forge_client import forge_merged_lookup
from teatree.utils.url_slug import pr_ref_from_url


def merged_away(ticket: Ticket, *, path: str, branch: str) -> str:
    """Why *branch* is not pushed again, or ``""``: the merge request the ticket recorded for it merged.

    A branch with no recorded merge request (a first push, another repo's branch) is pushed, and so is one whose
    merge request a follow-up reopen covers. A recorded one that still reads open here while the remote no longer
    holds the branch is asked of the forge, scoped to its own number: merged settles that row, unreadable waits.
    """
    pr_url = open_pr_url(ticket, path, branch)
    recorded = PullRequest.objects.filter(ticket=ticket, url=pr_url).first() if pr_url else None
    if recorded is None or recorded.state == PullRequest.State.CLOSED or was_reopened_over_url(ticket, recorded.url):
        return ""
    if recorded.state == PullRequest.State.MERGED:
        return f"{recorded.url} merged, so {branch} is not pushed again: a push would re-create it"
    return _dropped_after_its_merge(recorded, path, branch)


def _dropped_after_its_merge(recorded: PullRequest, path: str, branch: str) -> str:
    live = live_remote.read_live_remote(path)
    if live.failure or f"origin/{branch}" in live.heads:
        return ""
    read = forge_merged_lookup.read_merged_request(path, branch)
    if read.failure:
        return (
            f"the remote no longer holds {branch} and whether {recorded.url} merged could not be read: {read.failure}"
        )
    ref = pr_ref_from_url(recorded.url)
    merged = forge_merged_lookup.request_ref(read.row) if read.row is not None else None
    if ref is None or merged is None or not ref.same_pr(merged):
        return ""
    PullRequest.objects.settle_forge_state(recorded, "merged")
    return f"{recorded.url} merged and the remote no longer holds {branch}, so it is not pushed again"

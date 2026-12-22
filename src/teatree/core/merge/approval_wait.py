"""Whose approval an opened merge request waits for, in the words ``pr ensure-remote-pr`` returns."""

import httpx

from teatree.core.backend_protocols import BackendResolutionError, CodeHostBackend
from teatree.url_classify import repo_and_iid

UNREADABLE = "who must approve it could not be read from the forge"
_NOBODY_LISTED = "an eligible approver the forge does not list"


def waiting_for(host: CodeHostBackend, url: str) -> str:
    """The approval *url* is owed, naming who may give it; its author is never among them."""
    ref = repo_and_iid(url)
    if ref is None:
        return UNREADABLE
    slug, iid = ref
    try:
        state = host.get_mr_approvals(repo=slug, pr_iid=iid)
        author = host.fetch_pr_author(slug=slug, pr_id=iid).casefold()
    except (httpx.HTTPError, BackendResolutionError):
        return UNREADABLE
    if not author:
        return UNREADABLE
    left = state["approvals_left"]
    if left <= 0:
        return "no approval is owed"
    eligible = [who for who in state.get("eligible_approvers", []) if who.casefold() != author]
    who = ", ".join(eligible) or _NOBODY_LISTED
    return f"{left} approval{'s' if left > 1 else ''} from {who}; its author cannot give it"

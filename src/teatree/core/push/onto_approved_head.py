"""Whether a push may go onto its branch's own merge request while a colleague's approval or its queue holds the head.

The verdict, refused or let through, is recorded on the ticket for the board under :data:`APPROVED_HEAD_PUSHES`.
"""

from typing import Final

from teatree.core.forge_push_refs import BranchRef, local_tip
from teatree.core.models import PullRequest, Ticket
from teatree.core.push.judged_push import ObservedRemoteRef
from teatree.core.review.approved_head import HEAD_UNREAD, HeadPush, head_push
from teatree.core.review.mr_text_refresh import open_pr_url
from teatree.core.worktree.path_lookup import match_worktree_by_path
from teatree.utils import git_run
from teatree.utils.git_forge import ForgeGit

APPROVED_HEAD_PUSHES: Final = "approved_head_pushes"


def own_request(repo: str, branch: str) -> tuple[Ticket, str] | None:
    """The author ticket and the URL of the open merge request it delivers from *branch* of the checkout at *repo*."""
    row = match_worktree_by_path(repo)
    if row is None or row.branch != branch or row.ticket.role != Ticket.Role.AUTHOR:
        return None
    url = open_pr_url(row.ticket, repo, branch)
    return (row.ticket, url) if url and PullRequest.objects.open_of(row.ticket).filter(url=url).exists() else None


def onto_approved_head_refusal(sending: ForgeGit, branch: BranchRef, *, env: dict[str, str]) -> str:
    """Why nothing is pushed onto *branch*'s own merge request at the head the remote holds, ``""`` when it may be."""
    if (request := own_request(sending.checkout, branch.name)) is None:
        return ""
    ticket, url = request
    observed = ObservedRemoteRef.observe(sending, branch=branch, env=env)
    head = observed.sha
    if not observed.reachable:
        verdict = HeadPush(hold=f"{HEAD_UNREAD}{url} could not be read", unread=True)
    elif _adds_nothing(sending.checkout, branch, head):
        verdict = HeadPush()
    else:
        verdict = head_push(url, head)
    if verdict.line:
        ticket.merge_extra(merge_into_dicts={APPROVED_HEAD_PUSHES: {url: {"head": head, "line": verdict.line}}})
    elif approved_head_line(ticket.extra, url):
        ticket.merge_extra(pop_keys=[(APPROVED_HEAD_PUSHES, url)])
    return verdict.refusal


def _adds_nothing(repo: str, branch: BranchRef, head: str) -> bool:
    """The push leaves the held *head* where it is: it sends *head* itself, or an older commit without a lease."""
    tip = branch.commit or local_tip(repo=repo, ref=branch.tip_source)
    if not (head and tip):
        return False
    if tip == head:
        return True
    return not branch.lease and git_run.check(repo=repo, args=["merge-base", "--is-ancestor", tip, head])


def approved_head_line(extra: object, url: str) -> str:
    """The last recorded verdict of a push onto the held head of *url*."""
    pushes = extra.get(APPROVED_HEAD_PUSHES) if isinstance(extra, dict) else None
    return _line(pushes.get(url) if isinstance(pushes, dict) else None)


def approved_head_lines(ticket_ids: list[int]) -> dict[str, str]:
    """Per merge request URL of the tickets *ticket_ids*, the last recorded verdict of a push onto its held head."""
    recorded = Ticket.objects.filter(pk__in=ticket_ids).values_list(f"extra__{APPROVED_HEAD_PUSHES}", flat=True)
    return {
        url: line
        for pushes in recorded
        if isinstance(pushes, dict)
        for url, verdict in pushes.items()
        if (line := _line(verdict))
    }


def _line(verdict: object) -> str:
    return str(verdict.get("line") or "") if isinstance(verdict, dict) else ""

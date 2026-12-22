"""Whether the open merge requests of a ticket already hold the commits a push put on its branch."""

import logging
from collections.abc import Sequence
from dataclasses import dataclass

from teatree.core.merge.ci_rollup import CodeHostQuery
from teatree.core.models import PullRequest, Ticket
from teatree.started_tickets.push_job import Push
from teatree.utils import git
from teatree.utils.url_slug import pr_ref_from_url

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class Carried:
    """``unreadable`` names the merge requests whose head the forge did not give, and only while that decides."""

    carried: bool
    heads: tuple[str, ...] = ()
    unreadable: str = ""


def carried(ticket: Ticket, pushes: Sequence[Push]) -> Carried:
    """Every push is an open merge request head or an ancestor of one that its own checkout holds."""
    heads, unreadable = _open_heads(ticket)
    every_push_is_reached = all(any(_reaches(push, head) for head in heads) for push in pushes)
    return Carried(every_push_is_reached, heads, "" if every_push_is_reached else unreadable)


def _open_heads(ticket: Ticket) -> tuple[tuple[str, ...], str]:
    heads: list[str] = []
    unreadable: list[str] = []
    for row in PullRequest.objects.live().filter(ticket=ticket).order_by("pk"):
        if (ref := pr_ref_from_url(row.url)) is None:
            logger.warning(
                "the live merge request row %s of ticket %s has a URL no forge reference parses", row.url, ticket.pk
            )
            continue
        read = CodeHostQuery.for_ref(ref).live_head_read()
        if read.unreadable:
            unreadable.append(f"{row.url} named no head")
        else:
            heads.append(read.sha)
    return tuple(heads), "; ".join(unreadable)


def _reaches(push: Push, head: str) -> bool:
    sha = push["pushed_sha"]
    return sha == head or git.check(repo=push["path"], args=["merge-base", "--is-ancestor", sha, head])

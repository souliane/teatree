"""An open merge request's text kept to its branch's whole change: written again on the run's word or a moved scope.

The scope is the set of files the change touches. Only a description the factory itself sent is rewritten: what others
added after it is kept, and a description someone changed since is left as it is.
"""

import logging
from dataclasses import dataclass
from urllib.parse import urlparse

from django.tasks import task

from teatree.config.repos_row import DeclaredRow
from teatree.core.models.ticket import Ticket
from teatree.core.publishing.host import CodeHostPublishHost, build_publish_host
from teatree.core.publishing.publish import PublishKind, PublishRefusedError
from teatree.core.review.mr_text import MrText, MrTextRefusedError, TextRequest, read_change, ship_text
from teatree.core.review.mr_text_publish import MrTextWriter
from teatree.core.review.mr_text_record import SentText
from teatree.utils import git
from teatree.utils.forge import forge_from_remote
from teatree.utils.pr_branch_index import indexed_pr_url
from teatree.utils.run import CommandFailedError
from teatree.utils.url_slug import slug_from_issue_or_pr_url

logger = logging.getLogger(__name__)

SCOPE_UNCHANGED = "the change touches the files its text was written for"
EDITED = "the description was changed since the factory wrote it, so it is left as it is"
UNREAD = "the merge request's description could not be read"


def _kept_tail(live: str, sent: str, *, rewritten: bool) -> str | None:
    """What others added after the factory's text; ``None`` when the text the factory sent is no longer there."""
    if not sent.strip():
        return "" if rewritten else None
    if live.strip().startswith(sent.strip()):
        return live.strip()[len(sent.strip()) :]
    return None


@dataclass(frozen=True, slots=True)
class Refresh:
    """The description now live on the merge request, or why nothing was written."""

    published: str = ""
    reason: str = ""


@dataclass(frozen=True, slots=True)
class OpenMergeRequest:
    """A merge request the factory keeps the text of: its branch's checkout, and its URL."""

    repo_path: str
    branch: str
    pr_url: str


def refresh_mr_text(
    ticket: Ticket, target: OpenMergeRequest, *, rewritten: bool = False, host: CodeHostPublishHost | None = None
) -> Refresh:
    """Write the open merge request's title and description again from the whole change.

    *rewritten* is the run's own new text (``ticket pr-description``): it is written whatever the scope, and over a
    description the factory has no record of sending. Otherwise the text is written only once the scope moved, and a
    colleague's merge request, or one whose repository class cannot be read, keeps its title.
    """
    request = TextRequest.of(target.repo_path, target.branch, ticket)
    change, sent = read_change(request), SentText.of(ticket, target.branch)
    if not rewritten and frozenset(change.paths) == sent.paths:
        return Refresh(reason=SCOPE_UNCHANGED)
    host = host or build_publish_host(target.pr_url)
    live = host.read_back(PublishKind.PR_BODY, target.pr_url, "")
    if live is None:
        return Refresh(reason=UNREAD)
    if (kept := _kept_tail(live, sent.description, rewritten=rewritten)) is None:
        return Refresh(reason=EDITED)
    text = ship_text(request, change)
    whole = MrText(text.title, text.description + kept)
    project = slug_from_issue_or_pr_url(urlparse(target.pr_url).path)
    forge = forge_from_remote(target.pr_url) or "gitlab"
    retitle = rewritten or (bool(project) and not DeclaredRow.colleagues_read(project, forge))
    try:
        published = MrTextWriter(target.pr_url, host, request.overlay).publish(whole, retitle=retitle)
    except (PublishRefusedError, MrTextRefusedError) as refused:
        return Refresh(reason=str(refused))
    SentText(frozenset(text.paths), text.description).record(ticket, target.branch)
    return Refresh(published=published)


def open_pr_url(ticket: Ticket, repo_path: str, branch: str) -> str:
    """The merge request recorded for *branch* of the checkout's repository; ``""`` when none is."""
    try:
        repository_url = git.config_value(repo=repo_path, key="remote.origin.url")
    except (CommandFailedError, OSError):
        return ""
    return indexed_pr_url((ticket.extra or {}).get("pr_url_by_branch"), branch, repository_url=repository_url) or ""


@task()
def refresh_after_push(ticket_id: int, repo_path: str, branch: str) -> str:
    """After a push of *branch* landed: its open merge request's text follows a moved scope; the reason it did not."""
    ticket = Ticket.objects.get(pk=ticket_id)
    if not (pr_url := open_pr_url(ticket, repo_path, branch)):
        return "no merge request is recorded for the branch"
    reason = refresh_mr_text(ticket, OpenMergeRequest(repo_path, branch, pr_url)).reason
    if reason and reason != SCOPE_UNCHANGED:
        logger.info("The text of %s was not refreshed: %s", pr_url, reason)
    return reason

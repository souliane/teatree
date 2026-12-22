"""The factory merges its own pull request only at a head its published code review note passed.

It runs at the bound merge, before anyone's approval is read, so every route waits for the same note: the sweep with
or without a CLEAR, ``ticket merge`` and a merge the owner ordered. Ours is what one of our logins wrote or one of our
delivery tickets owns; someone else's is let by. An author or an own login the forge does not name waits, and so do
notes that cannot be read whole. The wait queues the note the passing review owes, and that note ends it.
"""

import logging

from teatree.core.backend_protocols import CodeHostBackend
from teatree.core.merge.ci_rollup import CodeHostQuery
from teatree.core.merge.errors import MergeAwaitingNoteError
from teatree.core.models import PullRequest, Ticket
from teatree.core.review.code_review_wording import NOTE_WAIT
from teatree.core.review.owed_note import queue_owed_note
from teatree.core.review.review_candidate import prove_own_pr
from teatree.core.review.self_review_note import SelfReviewNote
from teatree.core.self_forge_identities import MergeRequestAuthor
from teatree.utils.forge import pull_request_url
from teatree.utils.pr_ref import PrRef

logger = logging.getLogger(__name__)


def assert_review_note_published(query: CodeHostQuery, head_sha: str) -> None:
    ref = query.ref
    if why := _wait_reason(query.backend, ref, head_sha):
        msg = f"{ref.slug}#{ref.pr_id} {NOTE_WAIT}: {why}"
        raise MergeAwaitingNoteError(msg)


def _wait_reason(host: CodeHostBackend, ref: PrRef, head_sha: str) -> str:
    url = pull_request_url(ref.host_kind, ref.slug, ref.pr_id)
    proof = prove_own_pr(url, host)
    if not MergeRequestAuthor.our_login(host, url):
        return "our own login could not be read"
    if not proof.author:
        return "its author could not be read"
    if not proof.provably_ours and not _delivered_by_our_ticket(ref, url):
        return ""
    try:
        notes = host.list_pr_comments(repo=ref.slug, pr_iid=ref.pr_id)
    except Exception:
        logger.warning("the notes of %s could not be read, so its merge waits", url, exc_info=True)
        return "its notes could not be read"
    if not (refusal := SelfReviewNote.merge_refusal(notes, head_sha, writers=proof.identities)):
        return ""
    queued = "is queued" if queue_owed_note(url) else "could not be queued"
    return f"{refusal}; the note its passing review owes {queued}"


def _delivered_by_our_ticket(ref: PrRef, url: str) -> bool:
    """Whether a delivery ticket of ours owns it: a pull request the GitHub App opened names no login of ours."""
    ticket = PullRequest.objects.owning_ticket(slug=ref.slug, pr_id=ref.pr_id, pr_url=url)
    return ticket is not None and ticket.role == Ticket.Role.AUTHOR

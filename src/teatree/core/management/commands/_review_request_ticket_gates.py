"""What a review request waits for past the head's own review: an attestation queued and its own text passing.

The head and its clean review are :mod:`teatree.loop.scanners.review_ask_gate`'s; here a missing attestation is only
queued, and a title the overlay refuses is rewritten by the factory, never put to anyone.
"""

import logging
from dataclasses import dataclass

import httpx
from django.core.exceptions import ImproperlyConfigured

from teatree.core.backend_protocols import CodeHostBackend
from teatree.core.forge_host_factory import code_host_serving
from teatree.core.gates.anti_vacuity_gate import AntiVacuityAttestationError, check_anti_vacuity_attestation
from teatree.core.merge.ticket_gates import queue_the_attesting_review
from teatree.core.publishing.host import CodeHostPublishHost
from teatree.core.publishing.publish import PublishRefusedError
from teatree.core.review.mr_text import MrTextRefusedError
from teatree.core.review.mr_text_publish import MrTextUnreadableError, MrTextWriter
from teatree.core.review.own_review_hold import HOLD_NOTE_STANDS, OWN_TEXT_UNREADABLE, OWN_TEXT_UNREPAIRED
from teatree.loop.scanners.review_ask_gate import hold_note_after_takeover, live_head, resolved_ticket

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class OwnMergeRequest:
    """Our own merge request as the forge shows it now: the head the request binds to and its checked live title."""

    host: CodeHostBackend | None
    head: str = ""
    title: str = ""
    refusal: tuple[str, str] | None = None

    def head_now(self, mr_url: str) -> str:
        """The forge's head read again right before the post, ``""`` when it cannot be read."""
        return live_head(self.host, mr_url)


def own_merge_request(ticket_id: str, head: str, *, mr_url: str, overlay_name: str) -> OwnMergeRequest:
    """Our own merge request at the live *head* it was judged at: no earlier hold note, its text passing its check."""
    host = code_host_serving(mr_url, overlay_name)
    if standing := hold_note_after_takeover(host, head, mr_url=mr_url):
        return OwnMergeRequest(host, head, refusal=(HOLD_NOTE_STANDS, standing))
    title, refusal = own_text(host, ticket_id, mr_url=mr_url)
    return OwnMergeRequest(host, head, title, refusal)


def own_text(host: CodeHostBackend | None, ticket_id: str, *, mr_url: str) -> tuple[str, tuple[str, str] | None]:
    """``(title, refusal)``: the live title once the pair passes its check, rewritten when it failed, else why not.

    A text that cannot be read waits; one the factory could not rewrite is ``own_text_unrepaired``, which is repaired.
    """
    unreadable = (OWN_TEXT_UNREADABLE, "request review waits: the merge request's text could not be read.")
    if host is None:
        return "", unreadable
    ticket = resolved_ticket(ticket_id)
    try:
        checked = MrTextWriter.owned(mr_url, CodeHostPublishHost(host), ticket).repair(ticket)
    except MrTextUnreadableError:
        logger.warning("the text of %s could not be read, so its review request waits", mr_url)
        return "", unreadable
    except (MrTextRefusedError, PublishRefusedError) as unrepaired:
        logger.warning("the text of %s fails its overlay's check and was not rewritten: %s", mr_url, unrepaired)
        return "", (OWN_TEXT_UNREPAIRED, f"its own text fails its overlay's check and was not rewritten: {unrepaired}")
    except (ImproperlyConfigured, httpx.HTTPError, OSError, RuntimeError, ValueError):
        logger.warning("the text of %s could not be read, so its review request waits", mr_url, exc_info=True)
        return "", unreadable
    return checked.title, None


def queue_a_missing_attestation(ticket_id: str, head_sha: str, *, repo: str) -> None:
    """A missing anti-vacuity attestation never holds the request: the attesting review of the head is queued."""
    if (ticket := resolved_ticket(ticket_id)) is None or not head_sha.strip():
        return
    try:
        check_anti_vacuity_attestation(ticket, head_sha, transition="request review")
    except AntiVacuityAttestationError:
        queue_the_attesting_review(ticket, head_sha, repo=repo)

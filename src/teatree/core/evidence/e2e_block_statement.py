"""The one way an e2e block is stated: outside the factory, the note on the merge request first, then the record."""

from dataclasses import dataclass

from django.utils import timezone

from teatree.core.modelkit.advisory_lock import advisory_session_claim
from teatree.core.models import PullRequest, Ticket
from teatree.core.models.e2e_blocked_outside import (
    LOGIN_CAUSE,
    STACK_CAUSE,
    block_key,
    blocked_entry_at,
    has_run_for_request,
    record_block,
)
from teatree.core.models.e2e_checkout_inputs import PublishedE2eDiff, inputs_for_published_diff, published_request_at
from teatree.core.publishing.host import build_publish_host
from teatree.core.publishing.publish import PublishKind, PublishRefusedError, PublishRequest, publish_text


@dataclass(frozen=True, slots=True)
class E2eBlock:
    cause: str
    spec: str
    detail: str

    def note(self, head: str, *, merge_held: bool) -> str:
        if self.cause == LOGIN_CAUSE:
            return (
                f"The e2e {self.spec} was not run at {head[:8]}: the test site refused the test login. {self.detail}. "
                "The e2e still has to pass before review."
            )
        next_step = (
            "The merge stays refused until the required E2E passes or an admin waives it."
            if merge_held
            else "The E2E still has to pass wherever it can run."
        )
        return (
            f"The e2e {self.spec} was not run at {head[:8]}: {self.cause}, a cause outside the factory. "
            f"{self.detail}. {next_step}"
        )


def state_block(ticket: Ticket, head_sha: str, block: E2eBlock, *, request_id: int = 0) -> str:
    """Publish the note and record the block at *head_sha*, once; the refusal, or ``""`` once it is stated.

    A stack refusal is the factory's own: recorded with its time, never published, so it stops nothing.
    """
    head = head_sha.strip().lower()
    if block.cause == STACK_CAUSE:
        if not (blocked_entry_at(ticket, head, request_id=request_id) or {}).get("noted"):
            entry = {"cause": block.cause, "spec": block.spec, "detail": block.detail}
            record_block(ticket, head, {**entry, "recorded": timezone.now().isoformat()}, request_id=request_id)
        return ""
    request = published_request_at(ticket, head, request_id=request_id)
    if request is None:
        return (
            "the ticket has no verified open merge request at this head. "
            "For a specific request, pass --head-sha <request>:<sha>"
        )
    pr, diff = request
    with advisory_session_claim(f"e2e-block:{block_key(head, pr.pk)}") as claimed:
        if not claimed:
            return "the block note for this request and head is being published"
        ticket.refresh_from_db(fields=["extra"])
        if has_run_for_request(ticket, pr.url, head):
            return f"the e2e ran at {head[:8]}; it is judged on its result"
        if (entry := blocked_entry_at(ticket, head, request_id=pr.pk)) is not None and entry.get("noted"):
            return ""
        return _publish_block(ticket, pr, diff, block)


def _publish_block(ticket: Ticket, pr: PullRequest, diff: PublishedE2eDiff, block: E2eBlock) -> str:
    merge_held = block.cause != LOGIN_CAUSE and not inputs_for_published_diff(ticket, pr, diff).evidence_serves(
        blocked_lifts=False
    )
    note = block.note(diff.head, merge_held=merge_held)
    try:
        host = build_publish_host(pr.url)
        publish_text(PublishRequest(kind=PublishKind.COMMENT, target=pr.url, text=note), host, code_host=host.backend)
    except PublishRefusedError as exc:
        return f"the note was not published: {exc}"
    record_block(
        ticket,
        diff.head,
        {"cause": block.cause, "spec": block.spec, "detail": block.detail, "noted": timezone.now().isoformat()},
        request_id=pr.pk,
    )
    return ""

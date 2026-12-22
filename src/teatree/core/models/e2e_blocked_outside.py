"""An e2e that could not run for a cause outside the factory, stated once per merge request and head.

The record is written only after its one note on the merge request was published
(``teatree.core.evidence.e2e_block_statement``), and carries ``noted``. It counts at its own head only, and only
where no run was recorded at that head: an e2e that ran is judged on its result. A refused test login is recorded the
same way but never stands in for the run: it only stops the login being retried. A stack that did not come up is the
factory's own: it is recorded without a note, never stands in for the run, and its cause stays on this record.
"""

import re
from collections.abc import Mapping
from typing import TYPE_CHECKING
from urllib.parse import unquote, urlsplit

from teatree.core.models.e2e_checkout_inputs import published_request_at
from teatree.core.models.ticket_checkouts import open_merge_requests
from teatree.utils.network_host import is_loopback_host
from teatree.utils.url_slug import pr_ref_from_url

if TYPE_CHECKING:
    from teatree.core.models.e2e_gate_inputs import GateInputs
    from teatree.core.models.ticket import Ticket

BLOCKED_KEY = "e2e_blocked_outside"
ENVIRONMENT_CAUSE = "environment"
OUTSIDE_CAUSES = (ENVIRONMENT_CAUSE, "egress", "browser")
LOGIN_CAUSE = "login"
STACK_CAUSE = "stack"
RECORDED_CAUSES = (*OUTSIDE_CAUSES, LOGIN_CAUSE, STACK_CAUSE)


_MISSING_CHROME = re.compile(
    r"""browserType\.launch(?:PersistentContext)?: Chromium distribution ['"]chrome['"] is not found\b""", re.IGNORECASE
)
_REJECTED_REDIRECT = re.compile(
    r"\b(?:redirect_uri_mismatch|invalid_redirect_uri|(?:SSO|single sign-on) (?:redirect|callback).*?"
    r"""(?:unreachable|refused))\b.*?(https?://[^\s'"<>]+)""",
    re.IGNORECASE,
)


def browser_environment_fault(error: str) -> str:
    if _MISSING_CHROME.search(error):
        return "the spec requires Google Chrome and the browser image does not have it"
    if redirect := _REJECTED_REDIRECT.search(unquote(error)):
        try:
            host = urlsplit(redirect[1]).hostname or ""
            if is_loopback_host(host):
                return "the sign-on provider cannot use the local callback address"
        except ValueError:
            pass
    return ""


def block_key(head_sha: str, request_id: int = 0) -> str:
    head = head_sha.strip().lower()
    return f"{request_id}:{head}" if request_id else head


def recorded_entry(records: Mapping[str, object], key: str) -> dict[str, str] | None:
    entry = records.get(key)
    return entry if isinstance(entry, dict) and entry.get("cause") in RECORDED_CAUSES else None


def blocked_records(ticket: "Ticket") -> Mapping[str, object]:
    records = (ticket.extra or {}).get(BLOCKED_KEY)
    return records if isinstance(records, dict) else {}


def blocked_entry_at(ticket: "Ticket", head_sha: str, *, request_id: int = 0) -> dict[str, str] | None:
    """The block of *request_id* at the head; with no request named, the one open request's, else the head's own."""
    records = blocked_records(ticket)
    if request_id:
        return recorded_entry(records, block_key(head_sha, request_id))
    requests = list(open_merge_requests(ticket).values_list("pk", flat=True))
    bound = recorded_entry(records, block_key(head_sha, requests[0])) if len(requests) == 1 else None
    return bound or recorded_entry(records, block_key(head_sha))


def has_run_for_request(ticket: "Ticket", request_url: str, head: str) -> bool:
    from teatree.core.models.e2e_mandatory_run import E2eMandatoryRun

    ref = pr_ref_from_url(request_url)
    return bool(
        ref
        and ref.host
        and E2eMandatoryRun.objects.at_checkout(ticket, (head,), repo_slug=ref.slug, host=ref.host)
        .exclude(repository="", posted_url="")
        .exists()
    )


def blocked_outside_at(
    ticket: "Ticket", head_sha: str, *, request_id: int = 0, repo_slug: str = ""
) -> dict[str, str] | None:
    head = block_key(head_sha)
    if not any(key.endswith(f":{head}") for key in blocked_records(ticket)):
        return None
    match = published_request_at(ticket, head, request_id=request_id, repo_slug=repo_slug)
    if match is None:
        return None
    request, _ = match
    entry = blocked_entry_at(ticket, head, request_id=request.pk)
    if not entry or entry["cause"] not in OUTSIDE_CAUSES or not entry.get("noted"):
        return None
    return None if has_run_for_request(ticket, request.url, head) else entry


def blocked_reason_at(
    ticket: "Ticket", heads: tuple[str, ...], observed: "tuple[GateInputs, ...]", *, request_id: int = 0
) -> str:
    if any(
        inputs.frontend or inputs.required_legs or inputs.unread_requirements or inputs.unread_diff
        for inputs in observed
    ):
        return ""
    scope = {
        (inputs.head_sha, inputs.repo_slug, inputs.request_id or request_id)
        for inputs in observed
        if inputs.head_sha in heads
    }
    covered = {head for head, _repo, _request in scope}
    scope.update((head, "", request_id) for head in heads if head not in covered)
    blocks = [
        blocked_outside_at(ticket, head, repo_slug=repo, request_id=request) for head, repo, request in sorted(scope)
    ]
    if not blocks or any(block is None for block in blocks):
        return ""
    first = next(block for block in blocks if block is not None)
    return f"the e2e is blocked outside the factory ({first['cause']}): {first['detail']}"


def record_block(ticket: "Ticket", head_sha: str, entry: dict[str, str], *, request_id: int) -> None:
    ticket.merge_extra(merge_into_dicts={BLOCKED_KEY: {block_key(head_sha, request_id): entry}})

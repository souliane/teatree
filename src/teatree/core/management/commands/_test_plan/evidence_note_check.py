"""A run that links a posted note is recorded only after that note is read back from the ticket's own thread."""

import re
from dataclasses import dataclass, replace

from teatree.core.backend_factory import code_host_from_overlay
from teatree.core.backend_protocols import CodeHostBackend
from teatree.core.management.commands._test_plan.state import evidence_heads, find_ticket_marker, has_evidence_marker
from teatree.core.models.e2e_lane_receipt import E2eLaneReceipt
from teatree.core.models.e2e_mandatory_run import is_note_link
from teatree.core.models.pull_request import PullRequest
from teatree.core.models.ticket import Ticket
from teatree.core.models.ticket_e2e_route import diff_display_impacting
from teatree.core.self_forge_identities import issue_author_is_self, issue_author_login, self_identity_set
from teatree.types import RawAPIDict
from teatree.utils.forge import NOTE_ANCHORS
from teatree.utils.url_slug import pr_ref_from_url, project_slug_from_ref

__all__ = ["EvidenceNoteRefusedError", "StatedRun", "require_posted_evidence"]

_NOTE_ID = re.compile(rf"(?:{'|'.join(map(re.escape, NOTE_ANCHORS.values()))})(?P<id>[0-9]+)$")
#: A GitLab upload, or a file of a commit on GitHub: a branch's address would go with the branch.
_EMBEDDED_IMAGE = re.compile(
    r"\((?P<url>/uploads/[0-9a-f]{32}/[^)\s]+\.(?:png|jpe?g)"
    r"|https://github\.com/[^/)\s]+/[^/)\s]+/blob/[0-9a-f]{40}/[^)\s?]+\.(?:png|jpe?g)\?raw=true)\)",
    re.IGNORECASE,
)


class EvidenceNoteRefusedError(ValueError):
    """The linked note is not this ticket's evidence for the recorded commit."""


@dataclass(frozen=True, slots=True)
class StatedRun:
    tenant: str = ""
    target: str = ""
    receipt: E2eLaneReceipt | None = None
    screenshots: tuple[str, ...] = ()

    def executed_lane(self, spec: str, result: str) -> str:
        if self.receipt is None:
            return ""
        if (spec.strip(), result.strip().lower()) != (self.receipt.spec, self.receipt.result):
            msg = f"The linked receipt does not record {spec!r} as {result!r} in lane {self.receipt.lane!r}."
            raise EvidenceNoteRefusedError(msg)
        return self.receipt.lane

    def settle(self, *, tenant: str, target: str) -> tuple[str, str]:
        """Posted facts fill omitted flags; contradictory explicit flags are refused."""
        for name, flag, stated in (("tenant", tenant, self.tenant), ("target", target, self.target)):
            if flag and (stated or self.receipt is not None) and flag.strip().casefold() != stated.casefold():
                msg = f"--{name} {flag} contradicts the linked note, which states {stated}."
                raise EvidenceNoteRefusedError(msg)
        return tenant or self.tenant, target or self.target


_STATED = {name: re.compile(rf"^{name}: (?P<value>\S+)[ \t]*$", re.MULTILINE) for name in ("Tenant", "Target")}
_LANE_HEADER = re.compile(r"^Lane: (?P<lane>[^\r\n]+)$", re.MULTILINE)


def _stated_run(note: RawAPIDict, *, posted_url: str, head_sha: str) -> StatedRun:
    body = str(note.get("body", ""))
    header = body.partition("\n\n")[2].partition("\n\n")[0]
    receipt = E2eLaneReceipt.objects.filter(posted_url=posted_url).first()
    if receipt is not None:
        ref = pr_ref_from_url(posted_url)
        if (
            ref is None
            or not receipt.matches_head(ref, head_sha)
            or not find_ticket_marker(body, ticket_id=receipt.note_key)
        ):
            msg = "The linked note does not reference its runner receipt for this repository and head."
            raise EvidenceNoteRefusedError(msg)
        return StatedRun(tenant=receipt.tenant, target=receipt.target, receipt=receipt)
    if _LANE_HEADER.search(header):
        msg = "The linked note names a lane without its runner receipt."
        raise EvidenceNoteRefusedError(msg)
    stated = {
        name: found.group("value") if (found := pattern.search(body)) else "" for name, pattern in _STATED.items()
    }
    return StatedRun(tenant=stated["Tenant"], target=stated["Target"])


def _thread_key(url: str) -> str:
    return url.strip().rstrip("/").casefold().replace("/-/", "/")


def _thread_notes(ticket: Ticket, thread: str, host: CodeHostBackend) -> tuple[str, list[RawAPIDict]]:
    """The repository and notes of *thread* when it is the ticket's issue or one of its pull requests."""
    key = _thread_key(thread)
    if ticket.issue_url and _thread_key(ticket.issue_url) == key:
        return project_slug_from_ref(ticket.issue_url), host.list_issue_comments(issue_url=ticket.issue_url)
    for pull_request in PullRequest.objects.filter(ticket=ticket):
        if pull_request.iid.isdigit() and _thread_key(pull_request.url) == key:
            return pull_request.repo, host.list_pr_comments(repo=pull_request.repo, pr_iid=int(pull_request.iid))
    msg = f"{thread} is neither this ticket's issue nor one of its merge requests."
    raise EvidenceNoteRefusedError(msg)


def _refusal(note: RawAPIDict | None, *, thread: str, head_sha: str, host: CodeHostBackend) -> str:
    if note is None:
        return "the linked note is not on that thread."
    body = str(note.get("body", ""))
    if not has_evidence_marker(body):
        return "the linked note is not a posted test plan."
    if not issue_author_is_self(issue_author_login(note), self_identity_set(thread, host=host)):
        return "the linked note was not posted by one of our identities."
    heads = evidence_heads(body)
    if heads != {head_sha.lower()}:
        named = ", ".join(sorted(head[:12] for head in heads)) or "no commit"
        return f"the linked note names {named}, not {head_sha[:12]}. Post the evidence for the pushed head first."
    return ""


def _screenshots(body: str, *, repo: str, host: CodeHostBackend) -> tuple[str, ...]:
    """The pictures *body* embeds that a reader of *repo* sees on the forge; refused when there is none."""
    resolved: list[str] = []
    unresolved: list[str] = []
    try:
        for url in dict.fromkeys(found.group("url") for found in _EMBEDDED_IMAGE.finditer(body)):
            verification = host.verify_upload(repo=repo, upload={"url": url})
            if verification.ok:
                resolved.append(url)
            else:
                unresolved.append(f"{url.rsplit('/', 1)[-1]} ({verification.detail})")
    except Exception as exc:  # a picture that cannot be read is refused, never assumed to resolve
        msg = f"the pictures of the linked note cannot be read: {exc}"
        raise EvidenceNoteRefusedError(msg) from exc
    if resolved:
        return tuple(resolved)
    none_resolves = f" None of its pictures resolves on the forge: {'; '.join(unresolved)}." if unresolved else ""
    msg = (
        "the linked note embeds no screenshot, and a change visible in the application needs at least one."
        f"{none_resolves} Post the run's pictures with `pr post-test-plan --files`, or embed in the note what the "
        "forge already shows."
    )
    raise EvidenceNoteRefusedError(msg)


def require_posted_evidence(ticket: Ticket, *, head_sha: str, posted_url: str) -> StatedRun:
    """Refuse a note link unless the note is our posted test plan for *head_sha* on the ticket's own thread.

    A link that is not a note link is left alone: the run is then recorded as unpublished. The link is judged
    trimmed, exactly as the run stores it, so surrounding whitespace never skips the read-back. The result is
    what the note states about the tenant and environment of the run, with the screenshots it embeds for a
    change that shows in the application.
    """
    posted_url = posted_url.strip()
    if not is_note_link(posted_url):
        return StatedRun()
    thread, _, _fragment = posted_url.partition("#")
    note_id = _NOTE_ID.search(posted_url)
    host = code_host_from_overlay(ticket.overlay or None)
    if host is None or note_id is None:
        msg = "the linked note cannot be read: no code host is configured for this ticket."
        raise EvidenceNoteRefusedError(msg)
    try:
        repo, notes = _thread_notes(ticket, thread, host)
    except EvidenceNoteRefusedError:
        raise
    except Exception as exc:  # a note that cannot be read is refused, never assumed ours
        msg = f"the linked note cannot be read: {exc}"
        raise EvidenceNoteRefusedError(msg) from exc
    note = next((row for row in notes if str(row.get("id", "")) == note_id.group("id")), None)
    if reason := _refusal(note, thread=thread, head_sha=head_sha, host=host):
        raise EvidenceNoteRefusedError(reason)
    stated = _stated_run(note or {}, posted_url=posted_url, head_sha=head_sha)
    if not diff_display_impacting(ticket):
        return stated
    return replace(stated, screenshots=_screenshots(str((note or {}).get("body", "")), repo=repo, host=host))

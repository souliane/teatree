"""The single application-level issue-write facade: the description is the source of truth.

Requirements written only in comments are never read: a lane reads the
description. The fix
is not "also read the comments" — it is to stop normative text ever landing in a
comment, which means one seam owns every issue write and decides where the text
goes.

Five rules, each enforced here rather than in an agent-authored skill:

1.  **Dedupe before create.** :func:`create_or_extend` refuses to file until the
    closest OPEN tickets in the repo have been judged. A fitting ticket is extended; each
    completed outcome keeps its live candidate judgments in a private audit row.
2.  **No requirement comments.** :func:`record_issue_note` takes a closed
    :class:`NotePurpose`. The four normative purposes edit the current specification.
    Only ``status`` and ``evidence`` remain comments. There is no untyped
    note API.
3.  **A sweep posts no comments.** Passing ``sweep_run_id``, or running for a
    ``backlog_sweep`` task, refuses *every* comment purpose, so the zero-comment
    invariant holds below the skill that is supposed to honour it.
4.  **Every sweep mutation is attributable.** A ``sweep_run_id`` is recorded against
    the :class:`~teatree.core.models.TicketSweepRun` row, which is what makes the
    "changes tend to zero" metric a measurement rather than a claim. A ``backlog_sweep`` task
    writes only in the repositories with the ``sweep_issues`` action, under the run it began,
    and none while the ``repos`` row is unread (:mod:`~teatree.core.issue_writes.sweep_attribution`).
5.  **Our tickets only.** Every mutating path — description appends, closes and
    ``status`` / ``evidence`` comments alike — calls
    :func:`~teatree.core.self_forge_identities.require_self_authored_issue`, and a
    description write goes against the payload IT returned, so authority and body
    come from the same fetch.

**On conditional updates.** GitLab offers no precondition on an issue
update — its ``PUT`` takes no version — so the append emulates a compare-and-swap: rebase the section
onto the body just read, re-read immediately before the write and rebase again if
the body moved, write, then re-read and verify the marker landed AND the base text
survived. A lost race retries onto the newest body, bounded by
:data:`MAX_APPEND_ATTEMPTS`, after which it raises rather than reporting success.

What that does NOT close, and cannot without a forge precondition: a writer whose
compare read comes before our write and whose own write comes after it. Two such
writers each see a clean compare, and the later ``PUT`` replaces the earlier
section. If that later write lands after our verification re-read, we have
already reported success and the loss is invisible here. The emulation shrinks
that window from a writer's whole read-to-write span to one read-to-``PUT``
round-trip; it does not make it zero.
"""

import hashlib
import logging
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Literal

from teatree.core.backend_protocols import CodeHostBackend, IssueClose, IssueCloseReason, IssueResolutionSpec
from teatree.core.intake.factory_admission import refuse_admitting_labels
from teatree.core.issue_description import write_issue_description
from teatree.core.issue_writes.close_hold import ticket_hold
from teatree.core.issue_writes.issue_candidate_selection import OpenCandidates, closest_open_candidates, open_candidates
from teatree.core.issue_writes.issue_candidate_selection import description_of as _description_of
from teatree.core.issue_writes.issue_candidate_selection import issue_url_of as _issue_url_of
from teatree.core.issue_writes.issue_judgment_audit import CreateDecision, CreateOutcome, record_issue_judgment
from teatree.core.issue_writes.issue_repo import resolve_issue_repo as _resolve_repo
from teatree.core.issue_writes.note_authority import require_note_authority
from teatree.core.issue_writes.section_removal import DescriptionRemoval
from teatree.core.issue_writes.section_removal import remove_description_section as _remove_description_section
from teatree.core.issue_writes.specification import (
    NORMATIVE_PURPOSES,
    DescriptionSection,
    NotePurpose,
    rewrite_specification,
    section_marker,
)
from teatree.core.issue_writes.sweep_attribution import (
    loop_sweep_acting,
    record_sweep_change,
    refuse_unattributed_sweep_write,
)
from teatree.core.issue_writes.write_errors import DeferralRefusedError, IssueWriteConflictError
from teatree.core.publishing.deferral import deferral_refusal
from teatree.core.self_forge_identities import ExternalIssueRefusedError, require_self_authored_issue
from teatree.core.send_proxy import OutboundBlockedError, forge_from_url, route_forge_write
from teatree.types import RawAPIDict
from teatree.utils.url_slug import project_slug_from_ref

logger = logging.getLogger(__name__)

MAX_APPEND_ATTEMPTS = 4


class SweepCommentRefusedError(Exception):
    """Raised when a sweep tries to post a comment. Rule 3 admits no exception."""


@dataclass(frozen=True)
class AppendOutcome:
    """The result of one description append."""

    kind: Literal["appended", "already_present"]
    issue_url: str
    digest: str
    attempts: int = 1


@dataclass(frozen=True)
class NoteOutcome:
    """Where a note ended up."""

    kind: Literal["appended", "commented"]
    issue_url: str
    purpose: NotePurpose
    digest: str = ""
    comment_id: int = 0


@dataclass(frozen=True)
class IssueDraft:
    """The issue a caller wants to exist — filed as-is, or folded into a fitting ticket.

    ``action`` is the filer's own audit label, carried on the draft rather than passed
    beside it so one scrub serves both the leak gate and an audit trail that says WHICH
    filer wrote: a caller pre-scrubbing to keep its label would be scrubbed and audited
    twice for one create.
    """

    repo: str
    title: str
    body: str
    labels: tuple[str, ...] = ()
    action: str = "issue_create"
    forge: str = ""
    merge_request_to_resolve_discussions_of: int | None = None
    discussion_to_resolve: str = ""


def _digest(*parts: str) -> str:
    return hashlib.sha256("\x1f".join(parts).encode()).hexdigest()[:16]


def _scrub(text: str, *, target: str, repo: str, action: str, forge: str = "") -> str:
    """Route outbound text through the shared leak-gate/send-proxy seam.

    Every newly authored section or comment this module writes passes the SAME
    scrub the MCP and CLI writers use, so moving a requirement
    from a comment into a description cannot smuggle a customer codename onto a
    public forge.
    """
    return route_forge_write(forge=forge or forge_from_url(target), repo=repo, text=text, action=action, target=target)


def append_description_section(
    *,
    host: CodeHostBackend,
    issue_url: str,
    section: DescriptionSection,
    sweep_run_id: str = "",
) -> AppendOutcome:
    """Apply a marked edit to the current description or confirm a previous delivery.

    Authorize the edit before scrubbing its text. Recheck the description before
    writing and compare the result with what the forge returns. If the base
    changes, recheck authority and apply the edit to the latest description.
    """
    digest = section.identity or _digest(section.heading, section.body.strip())
    marker = section_marker(digest)
    refuse_unattributed_sweep_write(issue_url, sweep_run_id)
    fresh = require_self_authored_issue(host=host, issue_url=issue_url)
    repo = _resolve_repo(host, issue_url)
    text = _scrub(section.body, target=issue_url, repo=repo, action=section.action)

    for attempt in range(1, MAX_APPEND_ATTEMPTS + 1):
        current = _description_of(fresh)
        if marker in current:
            return AppendOutcome(kind="already_present", issue_url=issue_url, digest=digest, attempts=attempt)
        if _description_of(host.get_issue(issue_url)) == current:
            proposed = rewrite_specification(current, text, section=section, receipt=marker)
            _raise_on_transport_error(write_issue_description(host, issue_url=issue_url, body=proposed))
            landed = _description_of(host.get_issue(issue_url))
            rewritten = bool(section.spec_heading) or not proposed.startswith(current)
            if rewritten and marker in landed and proposed not in landed:
                msg = f"forge retained the edit marker without confirming the description on {issue_url}"
                raise IssueWriteConflictError(msg)
            expected = proposed if rewritten else current
            if marker in landed and expected in landed:
                record_sweep_change(sweep_run_id, issue_url)
                return AppendOutcome(kind="appended", issue_url=issue_url, digest=digest, attempts=attempt)
        logger.info("issue-hygiene: append to %s lost a race on attempt %d — rebasing", issue_url, attempt)
        if attempt < MAX_APPEND_ATTEMPTS:
            fresh = require_self_authored_issue(host=host, issue_url=issue_url)

    msg = f"could not confirm the description append on {issue_url} after {MAX_APPEND_ATTEMPTS} attempts"
    raise IssueWriteConflictError(msg)


def remove_description_section(*, host: CodeHostBackend, issue_url: str, removal: DescriptionRemoval) -> None:
    """Remove one marked section through the shared issue-write facade."""
    _remove_description_section(
        host=host,
        issue_url=issue_url,
        removal=removal,
        scrub=lambda body: _scrub(body, target=issue_url, repo=_resolve_repo(host, issue_url), action=removal.action),
        write=lambda body: _raise_on_transport_error(write_issue_description(host, issue_url=issue_url, body=body)),
    )


@dataclass(frozen=True)
class CloseOutcome:
    """What a close attempt did."""

    kind: Literal["closed", "external_refused"]
    issue_url: str
    digest: str = ""


def close_with_rationale(
    *,
    host: CodeHostBackend,
    issue_url: str,
    close: IssueClose,
    sweep_run_id: str = "",
    automatic: bool = False,
) -> CloseOutcome:
    """Record *why* in the DESCRIPTION, then close with *reason* and no comment.

    ``close_issue(comment=...)`` is a hidden comment seam: the reason a ticket was
    retired is exactly the kind of text a later reader needs, and a comment is where
    nothing looks. So the two halves are split — the rationale goes under the
    description's one ``Closed`` section, and only then does the issue close, carrying no comment.

    Order is load-bearing. A close whose reason failed to land is a ticket retired
    for no visible cause, so an unconfirmed append (or a leak refusal, which raises
    out of the scrub) leaves the issue OPEN and retryable. The reverse order would
    close first and lose the reason.

    Rule 5 applies: the guard runs inside the append, so a ticket someone else filed
    is neither annotated nor closed — it comes back as ``external_refused``.

    An *automatic* close, one no person ordered, also waits out a hand delivery's lease.

    A ``completed`` close claims the work was done, so it is refused before anything is
    written unless a delivered ticket or a merged closing pull request covers the issue, and
    a forge that records another reason than the one asked for is reported, not trusted.
    """
    from teatree.core.merge.partial_merge import completion_refusal
    from teatree.core.models import Ticket

    for ticket in Ticket.objects.matching_issue(issue_url):
        held = ticket_hold(ticket, automatic=automatic)
        if held:
            msg = f"{issue_url} stays open: ticket {ticket.pk} {held}"
            raise IssueWriteConflictError(msg)
    if deferred := deferral_refusal(close.rationale):
        msg = f"{issue_url} stays open: {deferred}"
        raise DeferralRefusedError(msg)
    reason = close.reason
    if reason is IssueCloseReason.COMPLETED and (refusal := completion_refusal(host, issue_url)):
        raise IssueWriteConflictError(refusal)
    try:
        outcome = append_description_section(
            host=host,
            issue_url=issue_url,
            section=DescriptionSection(heading="Closed", body=close.rationale, action=close.action),
            sweep_run_id=sweep_run_id,
        )
    except ExternalIssueRefusedError:
        return CloseOutcome(kind="external_refused", issue_url=issue_url)
    landed = _raise_on_transport_error(host.close_issue(issue_url=issue_url, reason=reason)).get("state_reason")
    if landed and landed != reason.value:
        msg = f"{issue_url} was closed, but the forge recorded {landed!r} instead of {reason.value!r}"
        raise IssueWriteConflictError(msg)
    return CloseOutcome(kind="closed", issue_url=issue_url, digest=outcome.digest)


def record_issue_note(
    *,
    host: CodeHostBackend,
    issue_url: str,
    purpose: NotePurpose | str,
    content: str,
    sweep_run_id: str = "",
) -> NoteOutcome:
    """Record *content* against *issue_url* in the place its *purpose* belongs.

    Normative purposes revise the current specification; ``status`` / ``evidence``
    post a comment, unless a sweep is active — Rule 3 refuses every comment while
    ``sweep_run_id`` is set. There is deliberately no default purpose: a caller
    that has not decided whether it is writing the specification or reporting on
    it has not decided where the text belongs.
    """
    try:
        resolved = NotePurpose(purpose)
    except ValueError as exc:
        allowed = ", ".join(p.value for p in NotePurpose)
        msg = f"an issue note needs an explicit purpose — one of: {allowed}"
        raise ValueError(msg) from exc
    if not content or not content.strip():
        msg = "an issue note needs non-empty content"
        raise ValueError(msg)

    if resolved in NORMATIVE_PURPOSES:
        outcome = append_description_section(
            host=host,
            issue_url=issue_url,
            section=DescriptionSection.for_note(resolved, content),
            sweep_run_id=sweep_run_id,
        )
        return NoteOutcome(kind="appended", issue_url=issue_url, purpose=resolved, digest=outcome.digest)

    if sweep_run_id or loop_sweep_acting():
        msg = f"a sweep posts no comments — {resolved.value} on {issue_url} must fold into the description instead"
        raise SweepCommentRefusedError(msg)

    require_note_authority(host=host, issue_url=issue_url)
    text = _scrub(content, target=issue_url, repo=_resolve_repo(host, issue_url), action=f"issue_note_{resolved.value}")
    raw = _raise_on_transport_error(host.post_issue_comment(issue_url=issue_url, body=text))
    comment_id = raw.get("id")
    return NoteOutcome(
        kind="commented",
        issue_url=issue_url,
        purpose=resolved,
        comment_id=comment_id if isinstance(comment_id, int) else 0,
    )


def write_issue_comment(
    *, host: CodeHostBackend, issue_url: str, body: str, action: str, comment_id: int | None = None
) -> RawAPIDict:
    text = _scrub(body, target=issue_url, repo=project_slug_from_ref(issue_url), action=action, forge=host.forge)
    if comment_id is None:
        return host.post_issue_comment(issue_url=issue_url, body=text)
    return host.update_issue_comment(issue_url=issue_url, comment_id=comment_id, body=text)


def label_issue(
    *, host: CodeHostBackend, issue_url: str, action: str, add: Sequence[str] = (), remove: Sequence[str] = ()
) -> RawAPIDict:
    if not (text := ", ".join((*add, *remove))):
        msg = f"name at least one label to add or remove on {issue_url}"
        raise ValueError(msg)
    if _scrub(text, target=issue_url, repo=_resolve_repo(host, issue_url), action=action) != text:
        msg = f"the label text for {issue_url} was changed by the forge write seam, so no label was changed"
        raise OutboundBlockedError(msg)
    edited = host.edit_issue_labels(issue_url=issue_url, add=tuple(add), remove=tuple(remove))
    return _raise_on_transport_error(edited)


def label_own_issue(
    *, host: CodeHostBackend, issue_url: str, action: str, add: Sequence[str], remove: Sequence[str]
) -> RawAPIDict:
    refuse_admitting_labels(where=issue_url, add=add, remove=remove)
    require_self_authored_issue(host=host, issue_url=issue_url)
    return label_issue(host=host, issue_url=issue_url, action=action, add=add, remove=remove)


def create_or_extend(
    *,
    host: CodeHostBackend,
    draft: IssueDraft,
    decisions: Sequence[CreateDecision],
    snapshot_urls: Iterable[str] | None = None,
    sweep_run_id: str = "",
) -> CreateOutcome:
    """File *draft* — but only after its closest open candidates have been judged.

    Decisions cover the closest set. A fitting open ticket outside it is refused;
    a fitting ticket in it is extended, and rejections need private audit reasons.
    A newly selected URL outside *snapshot_urls* returns ``stale_snapshot``.
    """
    candidates = closest_open_candidates(host=host, repo=draft.repo, title=draft.title, body=draft.body)
    all_open, live = candidates.all_open, candidates.closest
    if snapshot_urls is not None:
        appeared = tuple(sorted(set(live) - set(snapshot_urls)))
        if appeared:
            return CreateOutcome(kind="stale_snapshot", unjudged=appeared)
    outside = [
        d.candidate_url for d in decisions if d.fits and d.candidate_url in all_open and d.candidate_url not in live
    ]
    if outside:
        msg = f"fitting open ticket outside the judged set: {', '.join(sorted(outside))}"
        raise ValueError(msg)
    return _commit(host=host, draft=draft, candidates=candidates, decisions=decisions, sweep_run_id=sweep_run_id)


def create_or_extend_by_marker(
    *,
    host: CodeHostBackend,
    draft: IssueDraft,
    marker: str,
    sweep_run_id: str = "",
) -> CreateOutcome:
    """File *draft*, judging the backlog mechanically: a candidate fits iff its body carries *marker*.

    The entry point for a DETERMINISTIC filer — a retro escalation, a dream
    reconciliation — which already has a stable fingerprint and needs no agent to
    read the tracker. It is not a bypass: the backlog pass still happens, from the
    same single listing the commit is judged against, so a ticket that appeared
    mid-call cannot leave the judgment set incomplete. That shared listing is the
    reason this is a sibling of :func:`create_or_extend` rather than a wrapper
    around it — two independent reads would race into a spurious refusal.
    """
    if not marker.strip():
        msg = "an empty marker would judge every open ticket as fitting — pass the draft's fingerprint marker"
        raise ValueError(msg)
    live = open_candidates(host=host, repo=draft.repo)
    decisions = [
        CreateDecision(
            candidate_url=url,
            fits=marker in _description_of(issue),
            reason=f"marker {marker} {'found' if marker in _description_of(issue) else 'missing'}",
        )
        for url, issue in live.items()
    ]
    candidates = OpenCandidates(all_open=live, closest=live)
    return _commit(host=host, draft=draft, candidates=candidates, decisions=decisions, sweep_run_id=sweep_run_id)


def _commit(
    *,
    host: CodeHostBackend,
    draft: IssueDraft,
    candidates: OpenCandidates,
    decisions: Sequence[CreateDecision],
    sweep_run_id: str = "",
) -> CreateOutcome:
    """Apply *decisions* to the *live* backlog: extend the fitting ticket, or file once."""
    live = candidates.closest
    judged = {decision.candidate_url for decision in decisions}
    unjudged = tuple(sorted(set(live) - judged))
    if unjudged:
        msg = f"refusing to file on {draft.repo}: {len(unjudged)} open ticket(s) unjudged — {', '.join(unjudged)}"
        raise ValueError(msg)

    fitting = [decision for decision in decisions if decision.fits and decision.candidate_url in live]
    if fitting:
        outcome = _extend(host=host, target=fitting[0].candidate_url, draft=draft, sweep_run_id=sweep_run_id)
    else:
        unexplained = [d.candidate_url for d in decisions if d.candidate_url in live and not d.reason.strip()]
        if unexplained:
            msg = f"refusing to file on {draft.repo}: no rejection reason for {', '.join(sorted(unexplained))}"
            raise ValueError(msg)
        outcome = _create(host=host, draft=draft, sweep_run_id=sweep_run_id)

    record_issue_judgment(
        draft=draft, outcome=outcome, decisions=decisions, live_urls=live, open_count=len(candidates.all_open)
    )
    return outcome


def _extend(*, host: CodeHostBackend, target: str, draft: IssueDraft, sweep_run_id: str) -> CreateOutcome:
    """Fold the request into the fitting ticket, or report an external conflict.

    A fitting ticket somebody else filed is a genuine collision a human must
    resolve: it is neither edited nor duplicated, because filing our own copy
    alongside it is the duplication this rule exists to stop.
    """
    try:
        append_description_section(
            host=host,
            issue_url=target,
            section=DescriptionSection(heading="Request added", body=draft.body, action=draft.action),
            sweep_run_id=sweep_run_id,
        )
    except ExternalIssueRefusedError:
        return CreateOutcome(kind="external_conflict", issue_url=target)
    return CreateOutcome(kind="extended_existing", issue_url=target)


def _create(*, host: CodeHostBackend, draft: IssueDraft, sweep_run_id: str) -> CreateOutcome:
    """File the new ticket with the caller's scrubbed body and labels."""
    repo, action = draft.repo, draft.action
    clean_title = _scrub(draft.title, target=repo, repo=repo, action=action, forge=draft.forge)
    clean_body = _scrub(draft.body, target=repo, repo=repo, action=action, forge=draft.forge)
    clean_labels = [_scrub(label, target=repo, repo=repo, action=action, forge=draft.forge) for label in draft.labels]
    if draft.merge_request_to_resolve_discussions_of is not None or draft.discussion_to_resolve:
        created = host.create_issue_resolving_threads(
            IssueResolutionSpec(
                repo=repo,
                title=clean_title,
                body=clean_body,
                labels=tuple(clean_labels),
                merge_request_iid=draft.merge_request_to_resolve_discussions_of,
                thread_id=draft.discussion_to_resolve,
            )
        )
    else:
        created = host.create_issue(
            repo=repo,
            title=clean_title,
            body=clean_body,
            labels=clean_labels or None,
        )
    raw = _raise_on_transport_error(created)
    issue_url = _issue_url_of(raw)
    record_sweep_change(sweep_run_id, issue_url)
    return CreateOutcome(kind="created_new", issue_url=issue_url)


def _raise_on_transport_error(raw: RawAPIDict) -> RawAPIDict:
    """Surface a forge ``{"error": ...}`` as a retryable failure rather than a silent success.

    The transports answer an unresolvable project or URL with an error dict, not an
    exception. Letting that through would report a requirement as recorded when nothing
    was written.
    """
    error = raw.get("error") if isinstance(raw, dict) else None
    if error:
        raise IssueWriteConflictError(str(error))
    return raw if isinstance(raw, dict) else {}


__all__ = [
    "MAX_APPEND_ATTEMPTS",
    "NORMATIVE_PURPOSES",
    "AppendOutcome",
    "CloseOutcome",
    "CreateDecision",
    "CreateOutcome",
    "DeferralRefusedError",
    "DescriptionRemoval",
    "DescriptionSection",
    "IssueClose",
    "IssueDraft",
    "IssueWriteConflictError",
    "NoteOutcome",
    "NotePurpose",
    "SweepCommentRefusedError",
    "append_description_section",
    "close_with_rationale",
    "create_or_extend",
    "create_or_extend_by_marker",
    "open_candidates",
    "record_issue_note",
    "remove_description_section",
    "section_marker",
]

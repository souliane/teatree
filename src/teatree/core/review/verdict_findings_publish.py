"""Publish a recorded verdict's findings to the PR they were reached on.

Routing is by who authored the PR. A self-authored PR gets a passing review as ONE code review note
(one note per head, :mod:`teatree.core.review.self_review_note`); a HOLD there posts nothing, since it is a
defect found after the MR opened that the factory fixes, so the owner is told by DM whether its fix round
starts, and why not. A PR whose author cannot be read is
withheld. A colleague PR gets ONE submitted inline review: each anchored finding on its own line,
the rest in the summary. Every body first passes
the same comment checks as ``review post-comment`` (:mod:`teatree.core.review.comment_checks`) —
one failure withholds the whole review — then the two gates every colleague-visible forge body
must pass: the on-behalf pre-gate, and only for a review it lets through,
:func:`~teatree.core.send_proxy.route_forge_write` (public-repo leak scan + send-proxy
audit/allowlist).

An on-behalf block DMs the owner the findings, so the block can never also hide the content.
An unresolvable backend, an unreadable live head or diff, a forge refusal, a partial post, and a
review that does not read back all raise :class:`FindingsPublishError`.
"""

import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from django.core.exceptions import ImproperlyConfigured

from teatree.core.backend_protocols import BackendResolutionError, PartialReviewPublishError, PrReview
from teatree.core.backend_registry import get_backend_provider
from teatree.core.merge.host_kind import pr_web_url_for_repo_slug
from teatree.core.modelkit.forge_readability import head_sha_unreadable
from teatree.core.modelkit.gate_registry import RULE_DECIDED, get_resolver
from teatree.core.modelkit.task_failure_taxonomy import COMMENT_CHECK_PREFIX, OUTAGE_PREFIX, is_comment_check_refusal
from teatree.core.models.finding_standard import Finding, FindingDict, is_blocking, restates_a_plan_row
from teatree.core.models.review_verdict import ReviewVerdict
from teatree.core.overlay_loader import get_overlay_for_ticket, get_overlay_for_url
from teatree.core.review.code_review_wording import CODE_REVIEW
from teatree.core.review.comment_checks import ReviewDiffUnavailableError, review_refusal
from teatree.core.review.mr_outcome import OutcomeRecord, PublicationState, outcome_record
from teatree.core.review.outbound_wording import machinery_refusal
from teatree.core.review.posted_threads import closed_refusal, point_on_the_merge_request, posted_threads, review_marked
from teatree.core.review.review_candidate import prove_own_pr
from teatree.core.review.self_review_note import NoteTarget, NoteWrite, SelfReviewNoteError, write_review_note
from teatree.core.review.verdict_findings import (
    findings_payload,
    marker_for,
    postable_rows,
    review_for,
    review_of,
    said,
)
from teatree.core.review.verdict_findings_notice import tell_owner_findings, tell_owner_of_hold
from teatree.core.self_forge_identities import confirmed_self_identity_set
from teatree.core.send_proxy import WordingRefusedError
from teatree.utils.url_slug import pr_ref_from_url

if TYPE_CHECKING:
    from teatree.core.backend_protocols import CodeHostBackend
    from teatree.core.models.ticket import Ticket
    from teatree.types import RawAPIDict

logger = logging.getLogger(__name__)

ACTION = "post_review_findings"
"""The on-behalf action name this publish is gated under.

Decided as ``colleague_pr_review`` (:func:`teatree.core.colleague_actions.preset_action_name`):
a review critique posted under the user's name is a colleague voice, so a preset allows it
only by allowing colleague review, or the owner approves once.
"""


_NOT_POSTED = "findings NOT posted"


class FindingsPublishError(RuntimeError):
    """The findings could not be published — the caller must not read this as "nothing to post"."""


@dataclass(frozen=True, slots=True)
class PublishOutcome:
    """What one publish attempt did — every non-published case names its own reason."""

    published: bool = False
    comment_url: str = ""
    skipped_existing: bool = False
    self_review: bool = False
    blocked_reason: str = ""
    note: str = ""
    owner_told: bool = False


def publish_verdict_findings(
    verdict: ReviewVerdict,
    *,
    pr_url: str,
    backend: "CodeHostBackend | None" = None,
    include_nits: bool = True,
    answered_carries: bool = False,
) -> PublishOutcome:
    """Submit *verdict*'s findings as one inline review on its colleague PR at *pr_url*, or report why not.

    Idempotent per point: one our own thread or summary note already carries is not posted again.
    An empty *pr_url* withholds: a bare slug names no host, and a guessed one misreads the author.
    """
    payload = findings_payload(verdict)
    if not payload or (not include_nits and all(row["kind"] == "nit" for row in payload)):
        what = "inline findings" if payload else "findings"
        return PublishOutcome(note=f"verdict {verdict.pk} carries no {what} — nothing to publish")
    ref = pr_ref_from_url(pr_url)
    if ref is None:
        return PublishOutcome(blocked_reason=f"the forge hosting {verdict.slug} is unknown — findings withheld")

    target = f"{verdict.slug}#{verdict.pr_id}"
    host = backend if backend is not None else _resolve_backend(verdict.ticket, pr_url, target=target)
    stop = _stop_before_posting(host, verdict, pr_url=pr_url, target=target)
    if stop is not None:
        return _post_own_review_note(host, verdict, pr_url=pr_url, target=target) if stop.self_review else stop

    rows = [row for row in postable_rows(verdict) if include_nits or row["kind"] != "nit"]
    fresh = _points_not_on_the_forge(host, verdict, rows, pr_url=pr_url, answered=answered_carries)
    if not fresh:
        return _nothing_left_to_post(verdict, rows, target)
    reader = _diff_reader(host, ref.slug, ref.pr_id, target=target)
    if refusal := colleague_review_refusal(fresh, file_diffs=reader, repository=pr_url):
        return PublishOutcome(blocked_reason=refusal)
    review = review_for(verdict, only=fresh)
    outcome = _submit_gated(host, verdict, review=review, host_kind=ref.host_kind)
    if outcome.published:
        _confirm_landed(host, verdict, target=target)
    return outcome


def publish_on_record(
    recorded: ReviewVerdict, *, include_nits: bool = True, answered_carries: bool = False
) -> tuple[bool, str]:
    """Publish *recorded*'s findings to its PR, degrading loudly on any publish failure.

    A recorded verdict is the durable artifact; a forge outage or a withheld
    approval must not discard it. Every non-published case names its reason, so
    no caller can read silence as "there was nothing to post". A HOLD that posted, or that failed
    to post, DMs the owner once; a gate block has already done so.
    """
    if not recorded.findings:
        return False, ""
    target = f"{recorded.slug}#{recorded.pr_id}"
    try:
        outcome = publish_verdict_findings(
            recorded,
            pr_url=pr_web_url_for_repo_slug(recorded.slug, int(recorded.pr_id)),
            include_nits=include_nits,
            answered_carries=answered_carries,
        )
    except (RuntimeError, OSError, ValueError) as exc:
        logger.warning("findings of %s not posted: %s", target, exc)
        tell_owner_of_hold(recorded, f"Findings for {target} were NOT posted: {exc}", state="withheld", refusal=exc)
        return False, f"  {_NOT_POSTED} to {target}: {exc}"
    if outcome.published:
        tell_owner_of_hold(
            recorded, f"Findings for {target} are posted as inline comments: {outcome.comment_url}", state="posted"
        )
    elif outcome.blocked_reason and not (outcome.owner_told or outcome.self_review):
        tell_owner_of_hold(
            recorded,
            f"Findings for {target} were NOT posted: {outcome.blocked_reason}",
            state="withheld",
            refusal=outcome.blocked_reason,
        )
    return outcome.published, describe_outcome(recorded, outcome)


def publish_hold_findings(
    ticket: "Ticket", recorded: ReviewVerdict, *, answered_carries: bool = False
) -> OutcomeRecord:
    """Post a HOLD's blocking findings, keep the outcome on *ticket* and return what the server did.

    A failure never fails the caller; the owner is told once per verdict why the findings are not on the forge.
    """
    if recorded.verdict != ReviewVerdict.Verdict.HOLD:
        supersede_hold_note(recorded)
        return outcome_record(PublicationState.NONE, "the verdict holds no blocking finding")
    published, note = publish_on_record(recorded, include_nits=False, answered_carries=answered_carries)
    ticket.merge_extra(
        merge_into_dicts={
            "findings_publication": {recorded.reviewed_sha: {"published": published, "note": note.strip()}}
        }
    )
    return outcome_record(PublicationState.POSTED if published else PublicationState.NOT_POSTED, note)


def supersede_hold_note(recorded: ReviewVerdict, *, a_note_stands: bool = False) -> None:
    """Edit every hold note on the factory's own PR into this passing review; nothing new is posted.

    The notes are matched as they read on the forge, so when *a_note_stands* one no recorded hold names is taken over.
    """
    holds = ReviewVerdict.objects.for_pr(recorded.slug, recorded.pr_id).filter(verdict=ReviewVerdict.Verdict.HOLD)
    at_head = ReviewVerdict.objects.unreconciled_holds_at(
        slug=recorded.slug, pr_id=recorded.pr_id, head_sha=recorded.reviewed_sha
    )
    if not (a_note_stands or holds.exists()) or at_head:
        return
    target = f"{recorded.slug}#{recorded.pr_id}"
    try:
        pr_url = pr_web_url_for_repo_slug(recorded.slug, int(recorded.pr_id))
        host = _resolve_backend(recorded.ticket, pr_url, target=target)
        stop = _authorship_stop(host, recorded.ticket, pr_url=pr_url, target=target)
        if stop is not None and stop.self_review:
            _post_own_review_note(host, recorded, pr_url=pr_url, target=target, only_over_a_note=True)
    except (RuntimeError, OSError, ValueError) as exc:
        logger.warning("the hold note of %s was not superseded: %s", target, exc)


def colleague_review_refusal(
    rows: list[FindingDict], *, file_diffs: Callable[[], Mapping[str, str | None]], repository: str = ""
) -> str:
    """Why *rows* cannot be posted as one colleague review, or ``""``; asked before recording and at publish."""
    blocking_anchors = frozenset((row["file"], row["line"]) for row in rows if is_blocking(Finding.from_dict(row)))
    try:
        refusal = review_refusal(
            review_of(rows), file_diffs=file_diffs, blocking_anchors=blocking_anchors, repository=repository
        )
    except ReviewDiffUnavailableError as exc:
        return f"{OUTAGE_PREFIX} {exc}"
    return f"{COMMENT_CHECK_PREFIX}{refusal}" if refusal else ""


def unpostable_blocker_refusal(
    ticket: "Ticket", findings: object, *, pr_url: str, publication_ticket: "Ticket | None" = None
) -> str:
    """Why the blocking findings of a colleague-MR review cannot be posted as written, or ``""``.

    Asked before the verdict is recorded, so the reviewer rewords them instead of a hold standing on a point nobody
    reads. A diff that cannot be read for that check refuses too, so the review comes back when it can be read.
    """
    ref = pr_ref_from_url(pr_url)
    if ticket.role != ticket.Role.REVIEWER or not isinstance(findings, list) or ref is None:
        return ""
    rows = [Finding.from_dict(row) for row in findings if isinstance(row, dict)]
    rows = [row for row in rows if not restates_a_plan_row(row)]
    for row in rows:
        get_resolver(RULE_DECIDED)("machinery_term", row.summary, ref.slug, pr_url)
    if worded := next((refusal for row in rows if (refusal := machinery_refusal(row.summary, repo=ref.slug))), ""):
        return f"{COMMENT_CHECK_PREFIX}a finding {worded}: say it in plain review language and return the review"
    blocking = [finding.as_dict() for finding in rows if is_blocking(finding)]
    target = f"{ref.slug}#{ref.pr_id}"

    def file_diffs() -> Mapping[str, str | None]:
        host = _resolve_backend(publication_ticket or ticket, pr_url, target=target)
        return _diff_reader(host, ref.slug, ref.pr_id, target=target)()

    try:
        refusal = colleague_review_refusal(blocking, file_diffs=file_diffs)
    except (RuntimeError, OSError, ValueError) as exc:
        return f"{OUTAGE_PREFIX} {exc}"
    return (
        f"{refusal}; reword the blocking finding and return the review"
        if is_comment_check_refusal(refusal)
        else refusal
    )


def retry_owed_blockers(ticket: "Ticket", *, slug: str, pr_id: int, head_sha: str) -> None:
    """Post again the blockers of every hold standing at *head_sha* that the forge does not show."""
    for hold in ReviewVerdict.objects.unreconciled_holds_at(slug=slug, pr_id=pr_id, head_sha=head_sha):
        retry_hold_findings(ticket, hold)


def retry_hold_findings(ticket: "Ticket", hold: ReviewVerdict) -> None:
    """Post again a hold's blockers the forge does not show; a wording refusal is not retried."""
    recorded = ticket.extra.get("findings_publication") if isinstance(ticket.extra, dict) else None
    last = recorded.get(hold.reviewed_sha) if isinstance(recorded, dict) else None
    if isinstance(last, dict) and is_comment_check_refusal(str(last.get("note", ""))):
        return
    publish_hold_findings(ticket, hold, answered_carries=True)


def describe_outcome(recorded: ReviewVerdict, outcome: PublishOutcome) -> str:
    if outcome.published:
        return f"  posted findings to {recorded.slug}#{recorded.pr_id}: {outcome.comment_url}"
    if outcome.skipped_existing:
        return f"  findings already posted on {recorded.slug}#{recorded.pr_id} — not duplicated"
    if outcome.self_review:
        return f"  {outcome.note}"
    if outcome.blocked_reason:
        return f"  {_NOT_POSTED} (gate): {outcome.blocked_reason}"
    return f"  {outcome.note}"


def _stop_before_posting(
    host: "CodeHostBackend", verdict: ReviewVerdict, *, pr_url: str, target: str
) -> PublishOutcome | None:
    if refusal := closed_refusal(host.get_pr_open_state(pr_url=pr_url), target):
        return PublishOutcome(blocked_reason=refusal)
    stop = _authorship_stop(host, verdict.ticket, pr_url=pr_url, target=target)
    if stop is not None:
        return stop
    if _already_published(host, verdict):
        return PublishOutcome(skipped_existing=True, note=f"findings already posted on {target}")
    live_head = _live_head(host, verdict, target=target)
    if head_sha_unreadable(live_head):
        return PublishOutcome(
            blocked_reason=f"head unreadable: the forge named no live head for {target} — findings withheld"
        )
    if live_head != verdict.reviewed_sha:
        return PublishOutcome(blocked_reason=f"head moved: reviewed {verdict.reviewed_sha[:8]}, live {live_head[:8]}")
    return None


def _post_own_review_note(
    host: "CodeHostBackend", verdict: ReviewVerdict, *, pr_url: str, target: str, only_over_a_note: bool = False
) -> PublishOutcome:
    """The factory's own MR gets a passing review as one note; a hold stays inside and the owner is told."""
    live_head = _live_head(host, verdict, target=target)
    blocked = ""
    if head_sha_unreadable(live_head):
        blocked = f"head unreadable: no live head named for {target}"
    elif live_head != verdict.reviewed_sha:
        blocked = f"head moved: reviewed {verdict.reviewed_sha[:8]}, live {live_head[:8]}"
    _tell_owner_of_own_hold(verdict, pr_url, blocked)
    if blocked:
        return PublishOutcome(self_review=True, blocked_reason=blocked)
    try:
        written = write_review_note(
            NoteTarget(host, verdict.slug, int(verdict.pr_id), pr_url),
            head=live_head,
            verdict=verdict.verdict,
            only_over_a_note=only_over_a_note,
        )
    except SelfReviewNoteError as exc:
        if verdict.verdict == ReviewVerdict.Verdict.MERGE_SAFE:
            raise FindingsPublishError(str(exc)) from exc
        return PublishOutcome(self_review=True, note=f"an earlier {CODE_REVIEW} note on {target} is not retired: {exc}")
    return PublishOutcome(
        self_review=True,
        skipped_existing=written is NoteWrite.PRESENT,
        note=f"{CODE_REVIEW} note {written} on {target}",
    )


def _tell_owner_of_own_hold(verdict: ReviewVerdict, pr_url: str, blocked: str) -> None:
    from teatree.core.review.held_head_round import held_head_round_refusal

    if verdict.verdict != ReviewVerdict.Verdict.HOLD:
        return
    why = blocked or held_head_round_refusal(pr_url, verdict.reviewed_sha)
    outcome = f"no fix round starts: {why}" if why else "a fix round is requested on it"
    tell_owner_of_hold(verdict, f"The factory's own review holds {pr_url} after it opened; {outcome}.", state="own")


def _live_head(host: "CodeHostBackend", verdict: ReviewVerdict, *, target: str) -> str:
    try:
        return host.fetch_live_head_sha(slug=verdict.slug, pr_id=int(verdict.pr_id))
    except Exception as exc:
        msg = f"could not read the live head of {target} — findings withheld"
        raise FindingsPublishError(msg) from exc


def _nothing_left_to_post(verdict: ReviewVerdict, rows: list[FindingDict], target: str) -> PublishOutcome:
    if not rows:
        return PublishOutcome(note=f"verdict {verdict.pk} carries only notes for the factory — nothing to publish")
    return PublishOutcome(skipped_existing=True, note=f"{len(rows)} finding(s) already on {target} — not repeated")


def _points_not_on_the_forge(
    host: "CodeHostBackend", verdict: ReviewVerdict, rows: list[FindingDict], *, pr_url: str, answered: bool
) -> list[FindingDict]:
    """The rows a colleague still has to read: none once the review's marker is there, else no point already shown."""
    if not rows:
        return []
    ref = pr_ref_from_url(pr_url)
    try:
        raw = host.list_review_threads(repo=ref.slug, pr_iid=ref.pr_id) if ref is not None else []
    except Exception as exc:
        msg = f"could not read the threads on {verdict.slug}#{verdict.pr_id} — refusing to risk a duplicate post"
        raise FindingsPublishError(msg) from exc
    own = frozenset(
        confirmed_self_identity_set(pr_url, host=host, overlay=verdict.ticket.overlay if verdict.ticket else "") or ()
    )
    shown = posted_threads(raw, own_authors=own, pr_url=pr_url)
    if review_marked(shown, marker_for(verdict)):
        return []
    return [
        row
        for row in rows
        if not point_on_the_merge_request(
            shown, file=row["file"], text=said(row), blocking=row["kind"] != "nit", answered=answered
        )
    ]


def _authorship_stop(
    host: "CodeHostBackend", ticket: "Ticket | None", *, pr_url: str, target: str
) -> PublishOutcome | None:
    proof = prove_own_pr(pr_url, host, overlay=ticket.overlay if ticket else "")
    if proof.provably_ours:
        return PublishOutcome(self_review=True, note=f"self-authored PR {target}")
    if not proof.provably_a_colleagues:
        return PublishOutcome(
            blocked_reason=f"the author or our identities could not be read for {target}, "
            "so colleague authorship could not be confirmed — findings withheld"
        )
    return None


def _diff_reader(
    host: "CodeHostBackend", slug: str, pr_id: int, *, target: str
) -> Callable[[], Mapping[str, str | None]]:
    def read() -> Mapping[str, str | None]:
        try:
            return host.get_pr_file_diffs(repo=slug, pr_iid=int(pr_id))
        except Exception as exc:
            msg = f"could not read the diff of {target} for the TODO-anchor check — findings withheld"
            raise FindingsPublishError(msg) from exc

    return read


def _resolve_backend(ticket: "Ticket | None", pr_url: str, *, target: str) -> "CodeHostBackend":
    try:
        overlay = get_overlay_for_ticket(ticket) if ticket is not None else get_overlay_for_url(pr_url)
        host = get_backend_provider().get_code_host_for_url(overlay, pr_url)
    except (BackendResolutionError, ImproperlyConfigured):
        host = None
    if host is None:
        msg = (
            f"no code-host backend resolved for {target} — the findings cannot reach the PR. "
            f"Configure the overlay's forge credential, or read them with `t3 <overlay> review findings <pr-url>`"
        )
        raise FindingsPublishError(msg)
    return host


def _already_published(host: "CodeHostBackend", verdict: ReviewVerdict) -> bool:
    """Whether the forge shows this verdict's review; an unreadable answer raises rather than risk a duplicate."""
    try:
        return host.find_pr_review(repo=verdict.slug, pr_iid=int(verdict.pr_id), marker=marker_for(verdict))
    except Exception as exc:
        msg = f"could not read existing reviews on {verdict.slug}#{verdict.pr_id} — refusing to risk a duplicate post"
        raise FindingsPublishError(msg) from exc


def _confirm_landed(host: "CodeHostBackend", verdict: ReviewVerdict, *, target: str) -> None:
    unconfirmed = f"the review submitted to {target} does not read back — check the PR before a retry"
    try:
        landed = _already_published(host, verdict)
    except FindingsPublishError as exc:
        raise FindingsPublishError(unconfirmed) from exc
    if not landed:
        raise FindingsPublishError(unconfirmed)


def _scrubbed(review: PrReview, verdict: ReviewVerdict, *, host_kind: str, target: str) -> PrReview:
    from teatree.core.send_proxy import route_forge_write

    def scrub(text: str) -> str:
        return route_forge_write(forge=host_kind, repo=verdict.slug, text=text, action=ACTION, target=target)

    return replace(
        review,
        body=scrub(review.body),
        comments=tuple(replace(item, body=scrub(item.body)) for item in review.comments),
    )


def _submit_gated(
    host: "CodeHostBackend", verdict: ReviewVerdict, *, review: PrReview, host_kind: str
) -> PublishOutcome:
    from teatree.core.on_behalf_gate_recorded import (
        OnBehalfPartialPublishError,
        OnBehalfPostBlockedError,
        on_behalf_block_message,
        require_on_behalf_approval,
    )

    target = f"{verdict.slug}#{verdict.pr_id}"
    blocked = on_behalf_block_message(target, ACTION)
    if blocked:
        return _withheld_by_gate(verdict, target, blocked)
    try:
        scrubbed = _scrubbed(review, verdict, host_kind=host_kind, target=target)
    except WordingRefusedError as refused:
        return _withheld_by_gate(verdict, target, str(refused))

    def _publish() -> "RawAPIDict":
        try:
            posted = host.submit_pr_review(repo=verdict.slug, pr_iid=int(verdict.pr_id), review=scrubbed)
        except PartialReviewPublishError as exc:
            raise OnBehalfPartialPublishError((f"the findings review on {target} partly posted: {exc}", 1)) from exc
        except Exception as exc:
            msg = f"the forge refused the findings review on {target}: {exc}"
            raise FindingsPublishError(msg) from exc
        if posted.get("error"):
            msg = f"the forge refused the findings review on {target}: {posted['error']}"
            raise FindingsPublishError(msg)
        return posted

    try:
        posted = require_on_behalf_approval(target=target, action=ACTION, publish=_publish)
    except OnBehalfPostBlockedError as exc:
        return _withheld_by_gate(verdict, target, str(exc))
    except OnBehalfPartialPublishError as exc:
        msg = f"{exc} — a retry re-posts what landed, since the marker rides the last post"
        raise FindingsPublishError(msg) from exc
    return PublishOutcome(published=True, comment_url=_comment_url(posted, target))


def _withheld_by_gate(verdict: ReviewVerdict, target: str, reason: str) -> PublishOutcome:
    tell_owner_findings(
        verdict, f"Findings for {target} were NOT posted (on-behalf gate).", key=f"review-findings-blocked:{verdict.pk}"
    )
    return PublishOutcome(blocked_reason=reason, owner_told=True)


def _comment_url(posted: "RawAPIDict", target: str) -> str:
    url = posted.get("html_url") or posted.get("web_url")
    return str(url) if url else target

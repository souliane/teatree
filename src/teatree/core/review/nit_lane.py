"""Publish advisory review points inline on a colleague's PR; on the factory's own PR post none of them."""

import hashlib
import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from teatree.core.backend_protocols import PartialReviewPublishError, PrReview, PrReviewComment
from teatree.core.gates.privacy_gate import format_refusal, scan_outbound_text
from teatree.core.modelkit.finding_anchor import finding_anchor
from teatree.core.modelkit.forge_readability import head_sha_unreadable
from teatree.core.modelkit.task_failure_taxonomy import COMMENT_CHECK_PREFIX, NIT_HEAD_MOVED
from teatree.core.models.finding_standard import Finding, FindingKind
from teatree.core.on_behalf_gate_recorded import (
    OnBehalfPartialPublishError,
    on_behalf_block_message,
    require_on_behalf_approval,
)
from teatree.core.review import comment_checks
from teatree.core.review.comment_checks import ReviewDiffUnavailableError, comment_refusal, review_refusal
from teatree.core.review.nit_follow_up import NitForgeUnreadableError, NitLaneError, NitPoint
from teatree.core.review.nit_prefix import NIT_COMMENT_PREFIX, nit_comment
from teatree.core.review.nit_threads import thread_for_marker, thread_resolved
from teatree.core.review.outbound_wording import outbound_text_refusal
from teatree.core.review.posted_threads import (
    PostedThread,
    closed_refusal,
    colleague_thread_saying,
    posted_threads,
    state_unread,
    thread_carrying,
)
from teatree.core.review.review_candidate import prove_own_pr
from teatree.core.send_proxy import OutboundBlockedError, route_forge_write
from teatree.on_behalf_gate import OnBehalfContext
from teatree.utils.unified_diff import is_added_line
from teatree.utils.url_slug import pr_ref_from_url
from teatree.visibility import marker

if TYPE_CHECKING:
    from collections.abc import Mapping

    from teatree.core.backend_protocols import CodeHostBackend
    from teatree.types import RawAPIDict
    from teatree.utils.pr_ref import PrRef


logger = logging.getLogger(__name__)

NIT_ACTION = "post_review_nit"
#: The thread id a NIT of the factory's own review carries on its own PR: the run fixes nits before the push.
WITHHELD = "withheld"
IN_REVIEW_BODY = "in-review-body"
_UNTHREADED = frozenset({"already-said", WITHHELD, IN_REVIEW_BODY})


@dataclass(frozen=True, slots=True)
class NitReceipt:
    thread_ids: tuple[str, ...]
    head_sha: str


@dataclass(frozen=True, slots=True)
class _NitContext:
    ref: "PrRef"
    pr_url: str
    head_sha: str
    own_pr: bool
    own_authors: frozenset[str] = frozenset()

    def in_a_review_body(self, host: "CodeHostBackend", point: NitPoint) -> bool:
        """GitHub opens no thread for a nit listed in a review's body, so its marker is read back from that body."""
        marker = nit_point_marker(self.pr_url, self.head_sha, point)
        return host.find_pr_review(repo=self.ref.slug, pr_iid=self.ref.pr_id, marker=marker)


def review_nits(findings: Iterable[Finding]) -> tuple[NitPoint, ...]:
    return tuple(
        dict.fromkeys(
            NitPoint(finding.file, finding.line, finding.summary)
            for finding in findings
            if finding.kind == FindingKind.NIT
        )
    )


def validate_nit_comments(points: tuple[NitPoint, ...], *, pr_url: str = "") -> None:
    ref = pr_ref_from_url(pr_url) if pr_url else None
    for point in points:
        review = PrReview(
            commit_sha="",
            body="",
            comments=(PrReviewComment(path=point.file, line=point.line, body=nit_comment(point.summary)),),
            marker="",
        )
        if refusal := review_refusal(review, file_diffs=dict) or outbound_text_refusal(
            NIT_ACTION, nit_comment(point.summary), repo=ref.slug if ref is not None else ""
        ):
            message = f"{COMMENT_CHECK_PREFIX}{refusal}; revise the NIT and retry this head"
            raise NitLaneError(message)
        if ref is not None:
            scan = scan_outbound_text(
                text=f"{finding_anchor(point.file, point.line)}\n{nit_comment(point.summary)}",
                target_repo=ref.slug,
                forge=ref.host_kind,
            )
            if scan.refused:
                message = f"{COMMENT_CHECK_PREFIX}{format_refusal(scan)}; revise the NIT and retry this head"
                raise NitLaneError(message)


def _is_unpostable(point: NitPoint, pr_url: str) -> bool:
    try:
        validate_nit_comments((point,), pr_url=pr_url)
    except NitLaneError:
        return True
    return False


def _nit_point(row: dict) -> NitPoint | None:
    finding = Finding.from_dict(row)
    if finding.kind != FindingKind.NIT or not finding.summary.strip():
        return None
    return NitPoint(finding.file, finding.line, finding.summary)


def _is_unpostable_on_the_merge_request(point: NitPoint, pr_url: str) -> bool:
    return not pr_url or _is_unpostable(point, pr_url)


def _demote_unpostable(
    rows: list[object], pr_url_of: Callable[[], str], unpostable_at: Callable[[NitPoint, str], bool]
) -> list[object]:
    pr_url: str | None = None
    demoted: list[object] = []
    for row in rows:
        point = _nit_point(row) if isinstance(row, dict) else None
        if point is not None:
            pr_url = pr_url_of() if pr_url is None else pr_url
        unpostable = point is not None and unpostable_at(point, pr_url or "")
        demoted.append({**row, "kind": FindingKind.NOTE} if unpostable and isinstance(row, dict) else row)
    return demoted


def demote_unpostable_nits(raw_findings: object, *, pr_url_of: Callable[[], str]) -> object:
    """The findings with each NIT whose comment would be refused recorded as a NOTE: a nit never refuses a verdict."""
    if not isinstance(raw_findings, list):
        return raw_findings
    return _demote_unpostable(raw_findings, pr_url_of, _is_unpostable)


def demote_unpostable_critic_nits(raw_items: list[object], *, pr_url_of: Callable[[], str]) -> list[object]:
    """The merge critic's items with each NIT no one merge request can carry, or whose comment is refused, as a NOTE."""
    return [
        {**item, "points": _demote_unpostable(item["points"], pr_url_of, _is_unpostable_on_the_merge_request)}
        if isinstance(item, dict) and isinstance(item.get("points"), list)
        else item
        for item in raw_items
    ]


def nit_comment_rule_lines() -> tuple[str, ...]:
    summary_words = comment_checks.COLLEAGUE_PROSE_CAP_WORDS - len(NIT_COMMENT_PREFIX.split())
    return (
        "A `nit` finding is posted as a review comment and passes the comment check:",
        "  the poster writes exactly one `Nit:` label before its summary and leaves other findings unlabelled,",
        "  and a point an existing thread already carries is answered in that thread, never opened again,",
        f"  at most {comment_checks.COLLEAGUE_PROSE_CAP_PARAGRAPHS} paragraphs and {summary_words} words,",
        "  no @handle, no Slack ts, no tracker id beside coordination wording (ping, sync, loop in),",
        '  no unbacked claim ("is missing", "is wrong", "does not exist"):',
        "  checked, it is a blocking finding with its basis; unchecked, it is not posted or is asked as a question.",
        "A nit outside these limits is recorded as a note and not posted.",
    )


def nit_point_marker(pr_url: str, head_sha: str, point: NitPoint) -> str:
    identity = "\x1f".join((pr_url, head_sha, point.file, str(point.line), point.summary))
    digest = hashlib.sha256(identity.encode()).hexdigest()[:16]
    return f"<!-- {marker('nit-point')}:{digest} -->"


def _post_missing(
    host: "CodeHostBackend", *, pr_url: str, head_sha: str, points: tuple[NitPoint, ...], own_pr: bool
) -> None:
    ref = pr_ref_from_url(pr_url)
    if ref is None:
        message = "NIT pull request URL is unrecognized"
        raise NitLaneError(message)
    comments = tuple(
        PrReviewComment(
            path=point.file,
            line=point.line,
            body=route_forge_write(
                forge=ref.host_kind,
                repo=ref.slug,
                text=f"{nit_comment(point.summary)}\n{nit_point_marker(pr_url, head_sha, point)}",
                action=NIT_ACTION,
                target=f"{ref.slug}#{ref.pr_id}",
            ),
        )
        for point in points
    )
    review = PrReview(commit_sha=head_sha, body="", comments=comments, marker="")
    try:
        refusal = review_refusal(
            review, file_diffs=lambda: host.get_pr_file_diffs(repo=ref.slug, pr_iid=ref.pr_id), repository=pr_url
        )
    except ReviewDiffUnavailableError as exc:
        raise NitLaneError(str(exc)) from exc
    if refusal:
        message = f"{COMMENT_CHECK_PREFIX}{refusal}"
        raise NitLaneError(message)

    def publish() -> "RawAPIDict":
        try:
            result = host.submit_pr_review(repo=ref.slug, pr_iid=ref.pr_id, review=review)
        except PartialReviewPublishError as exc:
            raise OnBehalfPartialPublishError(("Inline NIT review partly posted", exc.landed)) from exc
        if result.get("error"):
            message = f"Inline NIT review refused: {result['error']}"
            raise NitLaneError(message)
        return result

    target, context = _nit_post_gate(ref, own_pr=own_pr)
    require_on_behalf_approval(target=target, action=NIT_ACTION, publish=publish, context=context)


def _nit_post_gate(ref: "PrRef", *, own_pr: bool) -> tuple[str, OnBehalfContext]:
    return f"{ref.slug}#{ref.pr_id}", OnBehalfContext(own_mr=own_pr, target=ref.slug)


def colleague_nit_post_hold(pr_url: str) -> str:
    """Why the on-behalf gate holds a nit post on a colleague's *pr_url*, or ``""``; asking writes nothing."""
    if (ref := pr_ref_from_url(pr_url)) is None:
        return ""
    target, context = _nit_post_gate(ref, own_pr=False)
    return on_behalf_block_message(target, NIT_ACTION, context=context)


def _target(host: "CodeHostBackend", pr_url: str, head_sha: str, points: tuple[NitPoint, ...]) -> _NitContext:
    ref = pr_ref_from_url(pr_url)
    if ref is None:
        message = "NIT pull request URL is unrecognized"
        raise NitLaneError(message)
    if not points or any(not point.summary.strip() for point in points):
        message = "Every NIT needs a summary"
        raise NitLaneError(message)
    live_head = host.fetch_live_head_sha(slug=ref.slug, pr_id=ref.pr_id)
    if head_sha_unreadable(live_head):
        unreadable = NitForgeUnreadableError("NIT review head could not be read from the forge")
        unreadable.head_unreadable = True
        raise unreadable
    if live_head != head_sha:
        message = NIT_HEAD_MOVED
        raise NitLaneError(message)
    state = host.get_pr_open_state(pr_url=pr_url)
    if refusal := closed_refusal(state, pr_url):
        raise NitForgeUnreadableError(refusal) if state_unread(state) else NitLaneError(refusal)
    proof = prove_own_pr(pr_url, host)
    if not (proof.provably_ours or proof.provably_a_colleagues):
        message = "NIT review authorship could not be confirmed"
        raise NitLaneError(message)
    return _NitContext(ref, pr_url, head_sha, proof.provably_ours, proof.identities)


def _on_added_lines(points: tuple[NitPoint, ...], diffs: "Mapping[str, str | None]") -> tuple[NitPoint, ...]:
    return tuple(point for point in points if is_added_line(diffs.get(point.file), point.line))


def _paired_comments(
    host: "CodeHostBackend", context: _NitContext, points: tuple[NitPoint, ...]
) -> tuple[tuple[NitPoint, ...], tuple[str, ...]]:
    ref, pr_url, head_sha = context.ref, context.pr_url, context.head_sha
    inline = _on_added_lines(points, host.get_pr_file_diffs(repo=ref.slug, pr_iid=ref.pr_id))
    # On a colleague's merge request a nit with no added line to carry it goes into the review's general note.
    general = tuple(point for point in points if point not in inline)
    threads = host.list_review_threads(repo=ref.slug, pr_iid=ref.pr_id)
    missing, carried = _unposted(threads, context, (*inline, *general))
    missing = tuple(point for point in missing if point in inline or not context.in_a_review_body(host, point))
    if missing:
        _post_missing(host, pr_url=pr_url, head_sha=head_sha, points=missing, own_pr=context.own_pr)
        threads = host.list_review_threads(repo=ref.slug, pr_iid=ref.pr_id)
    paired: list[NitPoint] = []
    thread_ids: list[str] = []
    for point in points:
        if point in carried:
            paired.append(NitPoint(point.file, point.line, point.summary, carried[point].permalink))
            thread_ids.append("already-said")
            continue
        found = thread_for_marker(threads, nit_point_marker(pr_url, head_sha, point), pr_url)
        if found is None and point in general and context.in_a_review_body(host, point):
            paired.append(NitPoint(point.file, point.line, point.summary, pr_url))
            thread_ids.append(IN_REVIEW_BODY)
            continue
        if found is None:
            message = "Inline NIT comment did not read back"
            raise NitLaneError(message)
        thread_id, permalink, _ = found
        paired.append(NitPoint(point.file, point.line, point.summary, permalink))
        thread_ids.append(thread_id)
    return tuple(paired), tuple(thread_ids)


def _unposted(
    threads: list["RawAPIDict"], context: _NitContext, inline: tuple[NitPoint, ...]
) -> tuple[tuple[NitPoint, ...], dict[NitPoint, PostedThread]]:
    """The points no thread carries yet, and those a thread of ours or a colleague's already says, with that thread."""
    pr_url, head_sha = context.pr_url, context.head_sha
    said = posted_threads(threads, own_authors=context.own_authors, pr_url=pr_url)
    unmarked = [p for p in inline if thread_for_marker(threads, nit_point_marker(pr_url, head_sha, p), pr_url) is None]
    carried = {
        p: found
        for p in unmarked
        if (
            found := thread_carrying(said, file=p.file, text=p.summary, blocking=False)
            or colleague_thread_saying(said, file=p.file, text=p.summary)
        )
    }
    return tuple(point for point in unmarked if point not in carried), carried


def _resolve_threads(host: "CodeHostBackend", context: _NitContext, thread_ids: tuple[str, ...]) -> None:
    ref = context.ref
    for thread_id in thread_ids:
        if thread_id in _UNTHREADED:
            continue
        current = host.list_review_threads(repo=ref.slug, pr_iid=ref.pr_id)
        if any(thread.get("id") == thread_id and not thread_resolved(thread) for thread in current):

            def resolve(target_thread_id: str = thread_id) -> "RawAPIDict":
                result = host.resolve_review_thread(repo=ref.slug, pr_iid=ref.pr_id, thread_id=target_thread_id)
                if result.get("error"):
                    message = f"NIT review thread resolution refused: {result['error']}"
                    raise NitLaneError(message)
                return result

            require_on_behalf_approval(
                target=f"{ref.slug}#{ref.pr_id}",
                action="resolve_review_nit",
                publish=resolve,
                context=OnBehalfContext(own_mr=context.own_pr, target=ref.slug),
            )
    current = host.list_review_threads(repo=ref.slug, pr_iid=ref.pr_id)
    states = {str(thread.get("id")): thread_resolved(thread) for thread in current}
    if any(states.get(thread_id) is not True for thread_id in thread_ids if thread_id not in _UNTHREADED):
        message = "NIT review thread resolution did not read back"
        raise NitLaneError(message)


def resolve_fixed_nit_threads(host: "CodeHostBackend", pr_url: str, thread_ids: tuple[str, ...]) -> None:
    """Resolve, with no code change, the threads earlier builds posted for nits on the factory's own merge request."""
    if (ref := pr_ref_from_url(pr_url)) is None:
        message = "NIT pull request URL is unrecognized"
        raise NitLaneError(message)
    _resolve_threads(host, _NitContext(ref, pr_url, "", own_pr=True), thread_ids)


def track_nits(*, host: "CodeHostBackend", pr_url: str, head_sha: str, points: tuple[NitPoint, ...]) -> NitReceipt:
    """Post *points* inline on a colleague's PR; on the factory's own PR post nothing and settle them."""
    try:
        context = _target(host, pr_url, head_sha, points)
        if context.own_pr:
            logger.info("%d NIT(s) of the factory's own review on %s are not posted", len(points), pr_url)
            return NitReceipt((WITHHELD,) * len(points), head_sha)
        for point in points:
            if refusal := comment_refusal(nit_comment(point.summary), general=False):
                message = f"{COMMENT_CHECK_PREFIX}{refusal}"
                raise NitLaneError(message)
        _, thread_ids = _paired_comments(host, context, points)
    except OutboundBlockedError as exc:
        raise NitLaneError(str(exc)) from exc
    return NitReceipt(thread_ids, head_sha)

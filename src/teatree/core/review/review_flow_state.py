"""The recorded facts of one merge request's review, read from the verdicts, the tickets and the forge."""

import datetime as dt
from collections.abc import Iterable

from teatree.core.merge.ci_rollup import CodeHostQuery
from teatree.core.models import MergeClear, ReviewVerdict, Task, Ticket
from teatree.core.models.finding_standard import FindingDict, is_blocking
from teatree.core.models.review_verdict import ReviewEvidenceGap
from teatree.core.publishing.forge_head import ForgeHead, ForgeHeadUnreadableError, read_forge_head
from teatree.core.review.posted_threads import PostedThread, point_on_the_merge_request, review_marked
from teatree.core.review.review_flow import ReviewDecision, ReviewFacts, ReviewState, decide_review
from teatree.core.review.verdict_findings import marker_for, said
from teatree.utils.url_slug import pr_ref_from_url


def review_decision(
    url: str, *, checks_green: bool = True, ci_read_at_head: bool = False, head: ForgeHead | None = None
) -> ReviewDecision:
    """What is true of the review of *url* now; raises :class:`ForgeHeadUnreadableError` when the forge does not say.

    *ci_read_at_head*: the caller read the pipeline green at the head itself, which verifies a review that could not.
    """
    return decide_review(
        review_facts(url, head or read_forge_head(url), checks_green=checks_green, ci_read_at_head=ci_read_at_head)
    )


def approval_review(url: str, expected_head: str, *, base_url: str = "") -> ReviewDecision:
    ref = pr_ref_from_url(url)
    if ref is None:
        message = f"{url} names no merge request"
        raise ForgeHeadUnreadableError(message)
    head = read_forge_head(url, base_url=base_url)
    if head.head_sha != expected_head:
        message = f"the head moved from {expected_head[:8]} to {head.head_sha[:8]}"
        raise ForgeHeadUnreadableError(message)
    queries = CodeHostQuery.for_ref(ref, base_url=base_url)
    green = queries.required_checks_status(head_sha=expected_head) == MergeClear.VerifyResult.GREEN
    decision = decide_review(review_facts(url, head, checks_green=green, ci_read_at_head=green))
    if decision.state not in {ReviewState.APPROVABLE, ReviewState.APPROVED}:
        message = (
            f"no clean review is recorded at its head with green required checks; the review stands at {decision.state}"
        )
        raise ForgeHeadUnreadableError(message)
    return decision


def review_facts(url: str, head: ForgeHead, *, checks_green: bool = True, ci_read_at_head: bool = False) -> ReviewFacts:
    ref = pr_ref_from_url(url)
    if ref is None:
        msg = f"{url} names no merge request"
        raise ForgeHeadUnreadableError(msg)
    tickets = list(Ticket.objects.filter(role=Ticket.Role.REVIEWER, issue_url=url))
    reviewed = ReviewVerdict.objects.for_review_target(ref)
    at_head = [verdict for verdict in reviewed if not verdict.is_stale_at(head.head_sha)]
    speaking = ReviewVerdict.objects.speaking_verdicts_at(
        slug=ref.slug, pr_id=ref.pr_id, head_sha=head.head_sha, at_head=at_head
    )
    unverified = [
        verdict
        for verdict in speaking
        if verdict.verdict == ReviewVerdict.Verdict.UNVERIFIED and not (ci_read_at_head and _only_ci_unread(verdict))
    ]
    judged = [verdict for verdict in speaking if verdict not in unverified]
    blockers = _blocking_rows(judged)
    if blockers and head.threads is None:
        msg = f"the notes of {ref.slug}#{ref.pr_id} at its head {head.head_sha[:8]} could not all be read"
        raise ForgeHeadUnreadableError(msg)
    return ReviewFacts(
        ours=bool(tickets or reviewed),
        running=Task.objects.filter(ticket__in=tickets, phase="reviewing", status__in=Task.Status.active()).exists(),
        mr_open=not (head.merged or head.closed),
        merged=head.merged,
        reviewed_at_head=bool(speaking),
        reviewed_older_head=bool(reviewed),
        blockers=len(blockers),
        blockers_carried=sum(_carried(verdict, head.threads or ()) for verdict in judged),
        held_without_blocker=not blockers and (bool(unverified) or any(v.stands_as_hold() for v in speaking)),
        checks_green=checks_green,
        approved_at_head=head.approved_at_head,
        approved_by_us=head.own_approval_at_head,
    )


def _only_ci_unread(verdict: ReviewVerdict) -> bool:
    """An unverified review whose one missing evidence is the pipeline, with no blocking finding of its own."""
    return set(verdict.evidence_gaps or []) == {ReviewEvidenceGap.CI_UNREADABLE} and not any(
        is_blocking(finding) for finding in verdict.structured_findings
    )


def reviewed_at_head_by(url: str, when: dt.datetime, *, with_blockers: bool) -> bool:
    """Whether a review of the head *url* shows now was already recorded at *when*, one holding blockers if asked."""
    ref = pr_ref_from_url(url)
    if ref is None:
        return False
    head = read_forge_head(url).head_sha
    return any(
        verdict.recorded_at <= when
        and not verdict.is_stale_at(head)
        and (not with_blockers or bool(_blocking_rows([verdict])))
        for verdict in ReviewVerdict.objects.for_review_target(ref)
    )


def _carried(verdict: ReviewVerdict, threads: tuple[PostedThread, ...]) -> int:
    rows = _blocking_rows([verdict])
    if review_marked(threads, marker_for(verdict)):
        return len(rows)
    return sum(
        point_on_the_merge_request(threads, file=row["file"], text=said(row), blocking=True, answered=True)
        for row in rows
    )


def _blocking_rows(verdicts: Iterable[ReviewVerdict]) -> list[FindingDict]:
    return [
        finding.as_dict() for verdict in verdicts for finding in verdict.structured_findings if is_blocking(finding)
    ]

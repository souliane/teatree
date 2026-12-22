"""Render a :class:`~teatree.core.models.review_verdict.ReviewVerdict`'s findings.

:func:`findings_payload` is the strict read: it refuses an unrenderable payload rather
than dropping it, so a count is always backed by content that renders. The two renderers
sit on top of it — one for the CLI, one for the review a colleague reads on their PR.

:func:`readable_findings` is its lenient sibling for the read-only ``review
status`` gate. The two are a pair: the strict read is for the surfaces
whose whole job is to DISPLAY findings, the lenient one for a surface that must
answer a question findings do not bear on.
"""

from dataclasses import dataclass

from teatree.core.backend_protocols import PrReview, PrReviewComment
from teatree.core.modelkit.finding_anchor import is_line_anchored
from teatree.core.models.finding_standard import Finding, FindingDict, FindingKind, is_blocking, restates_a_plan_row
from teatree.core.models.review_verdict import ReviewVerdict
from teatree.core.review.nit_prefix import nit_comment, plain_comment
from teatree.core.review.posted_threads import REVIEW_MARKER_PREFIX
from teatree.core.review.summary_bullet import summary_bullet

MARKER_PREFIX = REVIEW_MARKER_PREFIX
"""Prefix of the hidden marker every published findings review carries.

Dedup reads it back: equivalent findings at one PR head use the first verdict's
marker, so a second reviewer identity does not post the same review twice.
"""


class FindingsRenderError(ValueError):
    """A persisted findings payload cannot be rendered — loud, never a silent drop."""


def marker_for(verdict: ReviewVerdict) -> str:
    """The first equivalent verdict's marker preserves earlier published markers."""
    equivalent = ReviewVerdict.objects.for_pr(verdict.slug, verdict.pr_id).filter(
        reviewed_sha=verdict.reviewed_sha, verdict=verdict.verdict
    )
    publication_pk = min(int(row.pk) for row in equivalent if row.findings == verdict.findings)
    return f"{MARKER_PREFIX} pk={publication_pk} sha={verdict.reviewed_sha} -->"


def findings_payload(verdict: ReviewVerdict) -> list[FindingDict]:
    """*verdict*'s findings as serialisable dicts, refusing an unrenderable row.

    The strict sibling of ``structured_findings``, which drops a malformed row
    and leaves the count overstating what can be read.
    """
    rows = verdict.findings
    if not isinstance(rows, list):
        msg = f"verdict {verdict.pk} findings is {type(rows).__name__}, not a list — nothing can be rendered from it"
        raise FindingsRenderError(msg)
    return [_renderable(verdict, index, raw).as_dict() for index, raw in enumerate(rows)]


def _renderable(verdict: ReviewVerdict, index: int, raw: object) -> Finding:
    if not isinstance(raw, dict):
        msg = (
            f"verdict {verdict.pk} finding {index} is {type(raw).__name__}, not an object — "
            f"the recorded findings_count cannot be backed by readable content"
        )
        raise FindingsRenderError(msg)
    finding = Finding.from_dict(raw)
    if not finding.summary.strip():
        msg = f"verdict {verdict.pk} finding {index} has an empty summary — it would render as a blank line"
        raise FindingsRenderError(msg)
    return finding


@dataclass(frozen=True, slots=True)
class ReadableFindings:
    """What a read-only surface can show, plus why anything is missing."""

    payload: list[FindingDict]
    error: str
    recorded_count: int


def readable_findings(verdict: ReviewVerdict) -> ReadableFindings:
    """*verdict*'s findings for a READ-ONLY gate — degraded, never raising.

    Whether a finding RENDERS is unrelated to whether the head is SAFE TO APPROVE, so an
    unrenderable row must not turn a display defect into a blocked decision. The reason is
    carried rather than swallowed, and ``review findings`` stays the strict, loud surface.
    One bad row degrades the whole set: a partial render would re-open the same count/content
    disagreement from the other side.
    """
    rows = verdict.findings
    recorded_count = len(rows) if isinstance(rows, list) else 0
    try:
        payload = findings_payload(verdict)
    except FindingsRenderError as exc:
        return ReadableFindings(payload=[], error=str(exc), recorded_count=recorded_count)
    return ReadableFindings(payload=payload, error="", recorded_count=recorded_count)


def render_findings_text(verdict: ReviewVerdict) -> str:
    """*verdict*'s findings as the human CLI view, one ``[severity] location — summary`` per line."""
    payload = findings_payload(verdict)
    if not payload:
        return f"  no findings recorded on {verdict.verdict} verdict {verdict.pk} ({verdict.slug}#{verdict.pr_id})"
    header = (
        f"  {verdict.verdict} verdict {verdict.pk} for {verdict.slug}#{verdict.pr_id}"
        f"@{verdict.reviewed_sha[:8]} — {len(payload)} finding(s), reviewer={verdict.reviewer_identity}"
    )
    return "\n".join([header, *(f"  {_line(row)}" for row in payload)])


def review_for(verdict: ReviewVerdict, *, include_nits: bool = True, only: list[FindingDict] | None = None) -> PrReview:
    """*verdict*'s findings as one colleague review: each file-and-line finding inline, the rest as body bullets.

    The text contains the findings only. A nit starts with ``Nit:``.
    *only* narrows it to the rows still to post.
    """
    payload = postable_rows(verdict) if only is None else only
    if not include_nits:
        payload = [row for row in payload if row["kind"] != FindingKind.NIT]
    if not payload:
        msg = f"verdict {verdict.pk} has no findings — there is nothing to publish"
        raise FindingsRenderError(msg)
    return review_of(payload, commit_sha=verdict.reviewed_sha, marker=marker_for(verdict))


def review_of(rows: list[FindingDict], *, commit_sha: str = "", marker: str = "") -> PrReview:
    return PrReview(
        commit_sha=commit_sha,
        body="\n".join(_bullet(row) for row in rows if not is_line_anchored(row["file"], row["line"])),
        comments=tuple(
            PrReviewComment(path=row["file"], line=row["line"], body=said(row))
            for row in rows
            if is_line_anchored(row["file"], row["line"])
        ),
        marker=marker,
    )


def postable_rows(verdict: ReviewVerdict) -> list[FindingDict]:
    """*verdict*'s rows a colleague reads: nits and blocking code findings, never a note the factory keeps.

    A finding that restates a plan row is the factory's own and is never one of them.
    """
    findings = [Finding.from_dict(dict(row)) for row in findings_payload(verdict)]
    return [
        finding.as_dict()
        for finding in findings
        if not restates_a_plan_row(finding) and (finding.kind == FindingKind.NIT or is_blocking(finding))
    ]


def said(row: FindingDict) -> str:
    """The text posted for *row*, with a label only for a nit."""
    if row["kind"] == FindingKind.NIT:
        return nit_comment(row["summary"])
    return plain_comment(row["summary"])


def _bullet(row: FindingDict) -> str:
    return summary_bullet(row["file"], said(row))


def _line(row: FindingDict) -> str:
    finding = Finding.from_dict(dict(row))
    unproved = " (no reproduction: check first whether it is true)" if finding.unproved_blocker else ""
    return f"{finding.describe()}{unproved}"

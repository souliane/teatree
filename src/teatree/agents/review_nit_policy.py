"""Normalize returned review findings: nits, notes and description findings never hold a review.

A hold resting on a blocker its reviewer did not reproduce stays a hold: the finding is a note, the verdict stands.
"""

from dataclasses import replace
from itertools import starmap
from typing import TYPE_CHECKING, cast

from teatree.agents.result_schema import ReviewFinding, ReviewVerdictEnvelope
from teatree.agents.result_schema_review import review_verdict_of
from teatree.core.models.finding_standard import FindingKind, cites_the_unopened_merge_request, none_blocking
from teatree.core.models.review_verdict import Finding, ReviewVerdict

if TYPE_CHECKING:
    from collections.abc import Mapping


def normalize_review_envelope(envelope: ReviewVerdictEnvelope, *, opened: bool = True) -> ReviewVerdictEnvelope:
    raw_findings = envelope.get("findings")
    if not isinstance(raw_findings, list):
        return envelope
    rows = [(row, Finding.from_dict(row)) for row in raw_findings if isinstance(row, dict)]
    if not opened:
        rows = [(row, finding) for row, finding in rows if not cites_the_unopened_merge_request(finding)]
    rows = [(row, _text_finding_as_a_nit(finding)) for row, finding in rows]
    findings = [finding for _, finding in rows]
    normalized: ReviewVerdictEnvelope = {
        **envelope,
        "findings": list(starmap(_returned_row, rows)),
    }
    requested = review_verdict_of(envelope)
    blocking = not none_blocking(findings)
    checks_admit = not opened or str(envelope.get("gh_verify_result") or "green").strip().lower() == "green"
    if blocking and requested == ReviewVerdict.Verdict.MERGE_SAFE:
        normalized["verdict"] = ReviewVerdict.Verdict.HOLD
    elif (
        requested == ReviewVerdict.Verdict.HOLD
        and checks_admit
        and raw_findings
        and not blocking
        and not any(finding.unproved_blocker for finding in findings)
    ):
        normalized["verdict"] = ReviewVerdict.Verdict.MERGE_SAFE
    return normalized


def _text_finding_as_a_nit(finding: Finding) -> Finding:
    if finding.is_about_description_or_commit_message():
        return replace(finding, kind=FindingKind.NIT, severity="nit")
    return finding


def _returned_row(raw: "Mapping[str, object]", finding: Finding) -> ReviewFinding:
    row = cast("ReviewFinding", finding.as_dict())
    if isinstance(scenario := raw.get("failure_scenario"), str):
        row["failure_scenario"] = scenario
    return row

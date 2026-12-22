"""The human table and the JSON rows of ``work status``; both carry the same fields."""

from collections import Counter
from typing import TypedDict

from teatree.core.work_disposition.evidence import WorkEvidence
from teatree.core.work_disposition.verdict import Investigation, WorkDisposition

_HEADER = ("BRANCH", "VERDICT", "SAFE", "PROOF OR FIRST REASON", "ON TARGET", "LOOK")


class WorkStatusRow(TypedDict):
    branch: str
    repo: str
    target: str
    tip: str
    verdict: str
    safe_to_remove: bool
    proof: str
    reasons: list[str]
    notes: list[str]
    needs_investigation: bool
    paths_not_on_target: list[str]
    investigation: Investigation | None
    evidence: WorkEvidence


def json_rows(dispositions: list[WorkDisposition]) -> list[WorkStatusRow]:
    """One flat row per branch plus the full evidence, for agents and sweeps."""
    return [
        WorkStatusRow(
            branch=item.evidence.branch,
            repo=item.evidence.repo,
            target=item.evidence.target,
            tip=item.evidence.tip,
            verdict=item.verdict.value,
            safe_to_remove=item.safe_to_remove,
            proof=item.proof,
            reasons=list(item.reasons),
            notes=list(item.notes),
            needs_investigation=item.needs_investigation,
            paths_not_on_target=list(item.evidence.paths_not_on_target),
            investigation=item.investigation,
            evidence=item.evidence,
        )
        for item in dispositions
    ]


def table(dispositions: list[WorkDisposition]) -> str:
    """A fixed-width table, then one count per verdict."""
    rows = [_HEADER, *(_row(item) for item in dispositions)]
    widths = [min(max(len(row[col]) for row in rows), 70) for col in range(len(_HEADER))]
    lines = ["  ".join(cell[: widths[col]].ljust(widths[col]) for col, cell in enumerate(row)).rstrip() for row in rows]
    counts = Counter(item.verdict.value for item in dispositions)
    safe = sum(item.safe_to_remove for item in dispositions)
    summary = ", ".join(f"{verdict} {count}" for verdict, count in sorted(counts.items()))
    lines.append(f"\n{len(dispositions)} branch(es): {summary}; safe to remove {safe}")
    return "\n".join(lines) + "\n"


def _row(item: WorkDisposition) -> tuple[str, str, str, str, str, str]:
    evidence = item.evidence
    share = "all" if evidence.on_target else f"{len(evidence.paths_landed_once)}/{len(evidence.net_paths)}"
    detail = item.proof or (item.reasons[0] if item.reasons else "")
    verdict = item.verdict.value
    if item.investigation is not None and item.investigation.verdict:
        verdict = f"{verdict} (ai: {item.investigation.verdict})"
    return (
        evidence.branch,
        verdict,
        "yes" if item.safe_to_remove else "no",
        detail,
        share,
        "yes" if item.needs_investigation else "",
    )

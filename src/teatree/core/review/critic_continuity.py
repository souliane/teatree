"""Carry prior merge judgments and the changed-line delta into a new critic claim."""

from difflib import unified_diff
from pathlib import Path
from typing import TYPE_CHECKING

from teatree.core.modelkit.finding_anchor import finding_anchor
from teatree.core.models.critic_verdict import CriticVerdict
from teatree.core.models.ticket_worktree_checks import dispatch_worktree_path
from teatree.core.worktree.target_branch import resolve_target_branch
from teatree.quality.review_evidence import ReviewEvidenceError, read_review_evidence
from teatree.utils import git
from teatree.utils.run import CommandFailedError

if TYPE_CHECKING:
    from teatree.core.models.ticket import Ticket


_MAX_DELTA_CHARS = 24000


def review_evidence_contract(ticket: "Ticket", head_sha: str) -> str:
    worktree = dispatch_worktree_path(ticket)
    if not worktree:
        return "DETERMINISTIC EVIDENCE REPORT ONLY: ticket worktree missing; judge test_value from the PR diff."
    try:
        evidence = read_review_evidence(Path(worktree), head_sha)
    except ReviewEvidenceError as exc:
        return f"DETERMINISTIC EVIDENCE REPORT ONLY: {exc}; judge test_value from the PR diff."
    if evidence is None:
        return "DETERMINISTIC EVIDENCE REPORT ONLY: no receipt for this head; judge test_value from the PR diff."
    if any(not row.measured for row in evidence.matrix.rows):
        return f"DETERMINISTIC EVIDENCE REPORT ONLY: measurement incomplete.\n{evidence.render()}"
    return f"DETERMINISTIC EVIDENCE AT {head_sha}:\n{evidence.render()}"


def _changed_line_delta(ticket: "Ticket", head_sha: str, *, previous_head_sha: str) -> str | None:
    # The delta can exceed the cap though neither PR diff does, so an oversized one never shrinks on retry.
    worktree = dispatch_worktree_path(ticket)
    if not worktree:
        return None
    try:
        base_ref = resolve_target_branch(ticket, worktree)
        old_pr_diff = git.run_strict(
            repo=worktree, args=["diff", "--unified=0", f"{base_ref}...{previous_head_sha}", "--"]
        )
        new_pr_diff = git.run_strict(repo=worktree, args=["diff", "--unified=0", f"{base_ref}...{head_sha}", "--"])
    except (OSError, CommandFailedError):
        return None
    delta = "\n".join(
        unified_diff(
            old_pr_diff.splitlines(),
            new_pr_diff.splitlines(),
            fromfile="prior PR diff",
            tofile="current PR diff",
            lineterm="",
        )
    )
    return delta if len(delta) <= _MAX_DELTA_CHARS else None


def merge_critic_continuity(ticket: "Ticket", head_sha: str) -> str:
    from teatree.core.overlay_loader import get_all_overlays

    hooks = (overlay.merge_lineage for overlay in get_all_overlays().values())
    merge_lineage = next((hook for hook in hooks if hook is not None), None)
    lineage = None if merge_lineage is None else merge_lineage.read(ticket, head_sha)
    previous = (
        CriticVerdict.objects.filter(ticket=ticket, transition="merge")
        .exclude(head_sha=head_sha)
        .order_by("-recorded_at", "-pk")
        .first()
        if lineage is None
        else lineage.previous()
    )
    if previous is None:
        return (
            "FIRST PASS: inspect the complete PR diff and every changed file. Judge every merge item "
            "exhaustively; do not infer a pass from tests alone."
        )
    prior = "\n".join(
        f"- {item.slug}: {item.status}; {item.citation}; points: "
        + "; ".join(
            f"{point.id} {point.kind} {finding_anchor(point.file, point.line)} {point.summary}" for point in item.points
        )
        for item in previous.item_verdicts()
    )
    delta = _changed_line_delta(ticket, head_sha, previous_head_sha=previous.head_sha)
    if delta is None:
        instruction = (
            f"CONTINUITY FROM {previous.head_sha}: the changed-line delta to {head_sha} is unavailable "
            "(missing worktree, unreadable diff, or over the evidence limit). Fall back to a FULL fresh "
            "read: use gitlab_pr_diff for the complete current PR diff and read_file/search_files for "
            "touched modules, and judge every merge item from THAT, as a first pass would. State fixed or "
            "not_fixed with a citation for every prior finding below; a formerly passed item can still "
            "fail on what you read."
        )
        changed = "UNAVAILABLE — grade the complete current diff via your tools instead."
    else:
        instruction = (
            f"CONTINUITY FROM {previous.head_sha}: recheck each previous finding and state fixed or not fixed "
            "with a citation. Evaluate new concerns only on the changed lines shown below. Preserve prior "
            "passes for unchanged lines; a formerly passed item can fail only for a changed-line defect."
        )
        changed = delta or "(no changed lines)"
    resolution_demand = "" if lineage is None else lineage.resolution_demand()
    return f"{instruction}\nPrior judgment:\n{prior}\n{resolution_demand}Changed-line delta to {head_sha}:\n{changed}"


def merge_verdict_history(ticket: "Ticket") -> str:
    """Every merge verdict of *ticket*, oldest first, one line per citation entry."""
    lines = [
        f"- {verdict.head_sha} {item.slug}: {item.status}; {citation}"
        for verdict in CriticVerdict.objects.filter(ticket=ticket, transition="merge").order_by("recorded_at", "pk")
        for item in verdict.item_verdicts()
        for citation in item.citation.splitlines() or [""]
    ]
    if not lines:
        return ""
    return (
        "EARLIER MERGE VERDICTS (oldest first) — stay consistent with these earlier verdicts; a new finding on a "
        "test already judged must say what changed since it was judged:\n" + "\n".join(lines)
    )

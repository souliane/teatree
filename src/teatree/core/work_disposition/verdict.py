"""The rules that turn :class:`~.evidence.WorkEvidence` into one disposition.

``safe_to_remove`` is set by ONE path only: a LANDED verdict backed by a present-tense or
exact-commit proof (a branch with no net change is LANDED but never safe: its commits are
their only record, as the landed ladder holds), with no uncommitted work, no stash, nothing live, and the forge and
the task store both actually asked. Content that reached the target once and was later
rewritten is SUPERSEDED, never safe: a patch's earlier appearance is not a copy of the
branch as it stands (the rule ``branch_landed_for_teardown`` holds). UNKNOWN never
removes anything.
"""

from dataclasses import dataclass, field
from enum import StrEnum

from teatree.core.work_disposition.evidence import WorkEvidence

STALE_AFTER_DAYS = 21.0


class Verdict(StrEnum):
    LANDED = "LANDED"
    UNPUSHED_RELEVANT = "UNPUSHED-RELEVANT"
    UNPUSHED_STALE = "UNPUSHED-STALE"
    PUSHED_NO_MR = "PUSHED-NO-MR"
    OPEN_MR = "OPEN-MR"
    SUPERSEDED = "SUPERSEDED"
    LIVE = "LIVE"
    UNKNOWN = "UNKNOWN"


class LandedProof(StrEnum):
    ANCESTOR = "tip-is-an-ancestor-of-target"
    NO_NET_CHANGE = "no-net-change-against-merge-base"
    PATCHES_ON_TARGET = "every-patch-is-on-target"
    MERGE_CHANGES_NOTHING = "merging-it-changes-nothing-on-target"
    FORGE_MERGED_AT_TIP = "forge-merged-this-exact-tip"


@dataclass(frozen=True, slots=True)
class Investigation:
    """An AI reading of an ambiguous case: advisory, never a removal proof."""

    verdict: str
    confidence: str
    evidence: tuple[str, ...] = ()
    not_in_main: tuple[str, ...] = ()
    harness_error: str = ""


@dataclass(frozen=True, slots=True)
class WorkDisposition:
    """One branch's verdict, the proof behind it, and every reason it is not safe to remove."""

    evidence: WorkEvidence
    verdict: Verdict
    safe_to_remove: bool
    proof: str = ""
    reasons: tuple[str, ...] = ()
    needs_investigation: bool = False
    investigation: Investigation | None = None
    notes: tuple[str, ...] = field(default_factory=tuple)


def landed_proof(evidence: WorkEvidence) -> LandedProof | None:
    """The strongest deterministic proof that the branch's content is on the target, or ``None``."""
    if evidence.on_target:
        return LandedProof.ANCESTOR
    if not evidence.net_paths:
        return LandedProof.NO_NET_CHANGE
    if not evidence.unique_patches and not evidence.unique_merges and evidence.commits_ahead:
        return LandedProof.PATCHES_ON_TARGET
    if evidence.merge_noop:
        return LandedProof.MERGE_CHANGES_NOTHING
    if evidence.forge.merged_at_tip:
        return LandedProof.FORGE_MERGED_AT_TIP
    return None


def decide(evidence: WorkEvidence) -> WorkDisposition:
    """The verdict for *evidence*; precedence: unknown, live, open MR, uncommitted, landed, the rest."""
    if evidence.error:
        return WorkDisposition(
            evidence, Verdict.UNKNOWN, safe_to_remove=False, reasons=(evidence.error,), needs_investigation=True
        )
    if evidence.live.active_tasks:
        tasks = ", ".join(str(task) for task in evidence.live.active_tasks)
        return WorkDisposition(evidence, Verdict.LIVE, safe_to_remove=False, reasons=(f"active task(s) {tasks}",))
    if evidence.forge.open_mr_url:
        return WorkDisposition(
            evidence,
            Verdict.OPEN_MR,
            safe_to_remove=False,
            reasons=(f"open merge request {evidence.forge.open_mr_url}",),
        )
    if evidence.has_uncommitted_work:
        return WorkDisposition(
            evidence, Verdict.UNPUSHED_RELEVANT, safe_to_remove=False, reasons=_uncommitted_reasons(evidence)
        )
    proof = landed_proof(evidence)
    if proof is not None:
        blockers = _unchecked_reasons(evidence)
        if proof is LandedProof.NO_NET_CHANGE:
            blockers = ("no net change: the commits are their own only record", *blockers)
        return WorkDisposition(
            evidence,
            Verdict.LANDED,
            safe_to_remove=not blockers,
            proof=proof.value,
            reasons=blockers,
            notes=_notes(evidence),
        )
    return _not_landed(evidence)


def _not_landed(evidence: WorkEvidence) -> WorkDisposition:
    missing = evidence.paths_not_on_target
    reasons = (
        (f"{len(missing)} of {len(evidence.net_paths)} changed path(s) never reached {evidence.target}",)
        if missing
        else ()
    )
    partly = 0 < evidence.share_landed_once < 1
    ambiguous = partly or bool(evidence.landing_mentions)
    if not missing:
        reasons = (f"every changed path reached {evidence.target} once, and {evidence.target} changed it since",)
        return WorkDisposition(
            evidence,
            Verdict.SUPERSEDED,
            safe_to_remove=False,
            reasons=reasons,
            needs_investigation=True,
            notes=_notes(evidence),
        )
    stale = evidence.tip_age_days > STALE_AFTER_DAYS
    if evidence.commits_on_no_remote == 0 and evidence.remote_refs:
        return WorkDisposition(
            evidence,
            Verdict.PUSHED_NO_MR,
            safe_to_remove=False,
            reasons=reasons,
            needs_investigation=ambiguous or stale,
            notes=_notes(evidence),
        )
    verdict = Verdict.UNPUSHED_STALE if stale else Verdict.UNPUSHED_RELEVANT
    pushed = f"{evidence.commits_on_no_remote} commit(s) on no remote"
    return WorkDisposition(
        evidence,
        verdict,
        safe_to_remove=False,
        reasons=(pushed, *reasons),
        needs_investigation=ambiguous,
        notes=_notes(evidence),
    )


def _uncommitted_reasons(evidence: WorkEvidence) -> tuple[str, ...]:
    reasons = [
        f"{checkout.path}: {len(checkout.dirty_paths)} changed, {len(checkout.untracked_paths)} untracked"
        + (f" ({checkout.unreadable})" if checkout.unreadable else "")
        for checkout in evidence.checkouts
        if checkout.has_uncommitted_work
    ]
    reasons.extend(f"stash {stash}" for stash in evidence.stashes)
    return tuple(reasons)


def _unchecked_reasons(evidence: WorkEvidence) -> tuple[str, ...]:
    reasons = []
    if not evidence.forge.checked:
        reasons.append("the forge was not asked about an open merge request")
    if not evidence.live.checked:
        reasons.append("the task store was not asked whether a task uses it")
    reasons.extend(f"ticket {ticket} is not finished" for ticket in evidence.live.unfinished_tickets)
    return tuple(reasons)


def _notes(evidence: WorkEvidence) -> tuple[str, ...]:
    notes = [f"named in landing merge {mention}" for mention in evidence.landing_mentions]
    if evidence.net_paths and not evidence.on_target:
        notes.append(
            f"{len(evidence.paths_present_now)}/{len(evidence.net_paths)} changed path(s) identical on target now, "
            f"{len(evidence.paths_landed_once)} reached it at some point"
        )
    if evidence.paths_rewritten_on_target:
        notes.append(
            f"{len(evidence.paths_rewritten_on_target)} changed path(s) also rewritten on target since the fork"
        )
    return tuple(notes)

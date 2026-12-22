"""The gate rows of a factory merge request: each one a pure read of what is recorded at its head."""

from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, replace

from teatree.core.gates.merge_quality_gate import unmet_items
from teatree.core.models import CriticVerdict, MergeClear, ReviewVerdict, Ticket
from teatree.forge_client.gitlab_merge_request import GitLabMergeRequest, unresolved_threads
from teatree.merge_critic.critic_retry import parked_critic
from teatree.merge_gates.delta_carryover import CarryResult
from teatree.merge_gates.merge_gates import Gate, GateRow, GateState, MergeGates
from teatree.merge_gates.resurrected_tests import Resurrection
from teatree.types import RawAPIDict
from teatree.utils.pr_ref import PrRef


def resurrected_row(ticket: Ticket | None, found: Resurrection | None) -> GateRow:
    if ticket is None:
        return GateRow(Gate.RESURRECTED, GateState.NOT_APPLICABLE, "no owning ticket")
    if found is None:
        return GateRow(Gate.RESURRECTED, GateState.WAITING, "checked once every review it needs is in")
    return GateRow(Gate.RESURRECTED, found.state, found.detail)


def conflict_line(detail: RawAPIDict) -> str:
    return f"merge {detail.get('target_branch') or 'the target branch'} into the branch and resolve its conflicts"


# GitLab answers these while it (re)computes whether the branch merges; its has_conflicts is stale until then.
_STILL_CHECKING = frozenset({"unchecked", "checking", "cannot_be_merged_recheck", "cannot_be_merged_rechecking"})


def branch_row(detail: RawAPIDict) -> GateRow:
    target = str(detail.get("target_branch") or "")
    if detail.get("merge_status") in _STILL_CHECKING or detail.get("detailed_merge_status") in _STILL_CHECKING:
        return GateRow(Gate.BRANCH, GateState.UNCHECKED, "GitLab is still checking whether it merges")
    if detail.get("has_conflicts") or detail.get("detailed_merge_status") == "conflict":
        return GateRow(Gate.BRANCH, GateState.MISSING, conflict_line(detail))
    if not target:
        return GateRow(Gate.BRANCH, GateState.MISSING, "it has no target branch")
    return GateRow(Gate.BRANCH, GateState.MET, f"current with {target}")


def threads_row(merge_request: GitLabMergeRequest) -> GateRow:
    with suppress(Exception):
        open_threads = unresolved_threads(merge_request.discussions())
        if open_threads:
            return GateRow(Gate.THREADS, GateState.WAITING, f"a review thread is unresolved ({open_threads} open)")
        return GateRow(Gate.THREADS, GateState.MET)
    return GateRow(Gate.THREADS, GateState.UNCHECKED, "review discussions are unreadable")


def ci_row(status: str) -> GateRow:
    rows = {
        "green": GateRow(Gate.CI, GateState.MET),
        "pending": GateRow(Gate.CI, GateState.WAITING, "the pipeline is still running"),
        "failed": GateRow(Gate.CI, GateState.MISSING, "the pipeline failed"),
    }
    return rows.get(status, GateRow(Gate.CI, GateState.UNCHECKED, "the pipeline status is unreadable"))


@dataclass(slots=True)
class HeadChecks:
    row: GateRow
    failure_evidence: Callable[[], str]
    approved: bool | None = None

    def observe_approval[T: bool | str](self, read: Callable[[], T]) -> T | None:
        self.approved = None
        with suppress(Exception):
            approval = read()
            self.approved = bool(approval)
            return approval
        return None

    @property
    def eligible(self) -> bool | None:
        if self.row.state is GateState.UNCHECKED:
            return None
        return False if self.row.is_open else self.approved

    def failure_reason(self, head: str) -> str:
        return self.described().wait_reason(head) if self.row.state is GateState.MISSING else ""

    def described(self) -> GateRow:
        return (
            replace(self.row, detail=f"{self.row.detail}: {self.failure_evidence()}")
            if self.row.state is GateState.MISSING
            else self.row
        )

    def before_merge(self, merge_request: GitLabMergeRequest, head: str) -> str:
        return threads_row(merge_request).wait_reason(head) or self.described().wait_reason(head)

    @staticmethod
    def only_running(gates: MergeGates) -> bool:
        blocked = gates.first_open(Gate.BRANCH, Gate.THREADS, Gate.CI)
        return blocked is not None and blocked.gate is Gate.CI and blocked.state is GateState.WAITING


def review_row(review: ReviewVerdict | None, head: str, carry: CarryResult | None) -> GateRow:
    if review is None:
        why = f" ({carry.reason}, so the full chain runs)" if carry is not None else ""
        return GateRow(Gate.REVIEW, GateState.MISSING, f"no merge_safe review at {head[:8]}{why}")
    carried = f", carried: {carry.reason}" if carry is not None and carry.carried else ""
    return GateRow(Gate.REVIEW, GateState.MET, f"merge_safe by {review.reviewer_identity}{carried}")


def critic_row(ticket: Ticket | None, critic: CriticVerdict | None, head: str) -> GateRow:
    if ticket is None:
        return GateRow(Gate.CRITIC, GateState.NOT_APPLICABLE, "no owning ticket")
    if critic is None:
        parked = parked_critic(ticket, head)
        if parked is None:
            return GateRow(Gate.CRITIC, GateState.MISSING, f"no verdict at {head[:8]}")
        return GateRow(Gate.CRITIC, GateState.MISSING if parked.waits_for_owner else GateState.WAITING, parked.detail)
    unmet = unmet_items(critic)
    if unmet:
        return GateRow(Gate.CRITIC, GateState.MISSING, f"failed: {', '.join(unmet)}")
    return GateRow(Gate.CRITIC, GateState.MET, f"every item passed by {critic.grader_identity}")


def live_clear_id(ref: PrRef, head: str) -> int:
    clear = MergeClear.live_at(slug=ref.slug, pr_id=ref.pr_id, head=head)
    return clear.pk if clear is not None else 0


def clear_row(ref: PrRef, head: str) -> GateRow:
    issued = MergeClear.objects.filter(slug__iexact=ref.slug, pr_id=ref.pr_id, reviewed_sha=head).exists()
    return GateRow(Gate.CLEAR, GateState.MET if issued else GateState.MISSING)


def critic_lines(critic: CriticVerdict, unmet: list[str]) -> list[str]:
    judged = {item.slug: item.citation for item in critic.item_verdicts()}
    return [f"{slug}: {judged.get(slug) or 'not judged, or passed without a citation'}" for slug in unmet]

"""What the loop has read about a factory merge request, and the gate rows those facts give."""

from dataclasses import dataclass

from teatree.core.evidence.ticket_attribution import attribution_lines
from teatree.core.gates.merge_quality_gate import unmet_items
from teatree.core.models import CriticVerdict, ReviewVerdict, Ticket
from teatree.forge_client.gitlab_merge_request import GitLabMergeRequest
from teatree.loop.scanners.pr_sweep_types import PrSummary
from teatree.merge_gates.delta_carryover import CarryResult
from teatree.merge_gates.merge_e2e import E2eAtMerge
from teatree.merge_gates.merge_gate_rows import (
    HeadChecks,
    branch_row,
    clear_row,
    critic_lines,
    critic_row,
    resurrected_row,
    review_row,
    threads_row,
)
from teatree.merge_gates.merge_gates import Gate, GateRow, GateState, MergeGates
from teatree.merge_gates.resurrected_tests import Resurrection
from teatree.merge_gates.work_in_flight import delivering_ticket, work_in_flight
from teatree.types import RawAPIDict
from teatree.utils.pr_ref import PrRef


@dataclass(frozen=True, slots=True)
class FactoryFacts:
    merge_request: GitLabMergeRequest
    url: str
    ref: PrRef
    pr: PrSummary
    detail: RawAPIDict
    ticket: Ticket | None
    review: ReviewVerdict | None
    critic: CriticVerdict | None
    checks: HeadChecks
    e2e: E2eAtMerge
    carry: CarryResult | None = None
    resurrected: Resurrection | None = None

    @property
    def approved(self) -> bool:
        return self.checks.approved is True

    def gates(self) -> MergeGates:
        head = self.pr.head_sha
        approval = GateState.MET if self.approved else GateState.MISSING
        if self.checks.approved is None:
            approval = GateState.UNCHECKED
        return MergeGates(
            head=head,
            items=tuple(critic_lines(self.critic, unmet_items(self.critic))) if self.critic is not None else (),
            attribution=attribution_lines(
                self.ticket, slug=self.ref.slug, number=self.ref.pr_id, forge=self.ref.host_kind, target_url=self.url
            ),
            work=work_in_flight(
                delivering_ticket(
                    self.ticket,
                    url=self.url,
                    slug=self.ref.slug,
                    source_branch=str(self.detail.get("source_branch") or ""),
                ),
                head,
            ),
            rows=(
                branch_row(self.detail),
                threads_row(self.merge_request),
                self.checks.described(),
                self.e2e.row,
                review_row(self.review, head, self.carry),
                resurrected_row(self.ticket, self.resurrected),
                critic_row(self.ticket, self.critic, head),
                GateRow(Gate.APPROVAL, approval),
                clear_row(self.ref, head),
            ),
        )

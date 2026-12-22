"""A merge_safe verdict that fails rubric rows is a HOLD: a planning pass answers planning rows, coding the rest."""

import logging
from typing import TYPE_CHECKING

from teatree.agents.result_schema_review import review_verdict_of
from teatree.agents.review_rubric_recorder import failed_ordinals_under_merge_safe, held_envelope, hold_for_unmet_rows
from teatree.core.factory.task_relevance import RUBRIC_GRADING_MARKER
from teatree.core.merge.ticket_resolution import gated_ticket_for_review_task
from teatree.core.modelkit.phases import phase_spellings
from teatree.core.models import Finding, InvalidTransitionError, ReviewVerdict, Rubric, Task, Ticket
from teatree.core.models.finding_standard import PLANNING_BASIS, FindingKind, is_blocking, rests_only_on
from teatree.core.models.rubric_grading_rules import MergeSafeOverFail
from teatree.core.models.rubric_planning_rows import PLANNING_HOLD_MARKER, planning_row_ordinals
from teatree.core.models.ticket_scheduling import PLANNING_HANDOFF_KEY
from teatree.core.review.rubric_regrade import failed_ordinals

if TYPE_CHECKING:
    from teatree.agents.result_schema import ReviewVerdictEnvelope
    from teatree.core.models.rubric_grading_rules import GradingScope
    from teatree.core.models.types import RubricGrade

logger = logging.getLogger(__name__)


def hold_for_failed_rows(
    scope: "GradingScope | None",
    envelope: "ReviewVerdictEnvelope",
    grades: "list[RubricGrade]",
    *,
    head: str,
) -> "ReviewVerdictEnvelope":
    """The envelope as it is recorded: a merge_safe answer over FAIL rows is a HOLD, never a refusal."""
    failed = failed_ordinals_under_merge_safe(scope, envelope, grades)
    if scope is None:
        return envelope
    outcome = scope.merge_safe_over_fail(failed)
    if outcome == MergeSafeOverFail.UNMET_HOLD:
        return hold_for_unmet_rows(scope, envelope, grades, failed)
    if outcome != MergeSafeOverFail.PLANNING_HOLD:
        return envelope
    finding = Finding(
        severity="major", summary=_rows_summary(failed, head), kind=FindingKind.BLOCKING, basis=PLANNING_BASIS
    )
    return held_envelope(envelope, finding)


def _rows_summary(failed: "list[int] | frozenset[int]", head: str) -> str:
    rows = ", ".join(f"#{ordinal}" for ordinal in sorted(failed))
    return (
        f"Rubric rows {rows} grade the plan, not the code, and were graded FAIL. Add a measurement of the live "
        f"system with its venue named (for a frontend ticket, the deployed test environment), taken at "
        f"the reviewed head {head}, to the plan, then re-grade those rows. The code needs no change for them."
    )


def _planning_rows_only_fail(findings: list[Finding], ticket: "Ticket | None", head: str) -> frozenset[int]:
    """The failed rows when every one grades the plan and no located finding blocks on the code, else empty."""
    rubric = Rubric.objects.active_for_ticket(ticket) if ticket is not None else None
    failed = failed_ordinals(rubric, head) if rubric is not None else frozenset()
    code_blocks = any(is_blocking(finding) and finding.basis != PLANNING_BASIS and finding.file for finding in findings)
    return failed if rubric is not None and failed <= planning_row_ordinals(rubric) and not code_blocks else frozenset()


def route_planning_hold(task: Task, envelope: "ReviewVerdictEnvelope", *, head: str) -> str:
    raw_findings = envelope.get("findings")
    findings = [Finding.from_dict(row) for row in raw_findings if isinstance(row, dict)] if raw_findings else []
    if review_verdict_of(envelope) != ReviewVerdict.Verdict.HOLD:
        return ""
    ticket = gated_ticket_for_review_task(task)
    failed = _planning_rows_only_fail(findings, ticket, head)
    if not (rests_only_on(findings, (PLANNING_BASIS,)) or failed):
        return ""
    marker = f"{PLANNING_HOLD_MARKER} head={head}"
    if ticket is None or ticket.role != Ticket.Role.AUTHOR or _planning_task_minted(ticket, marker):
        return ""
    summary = next(
        (finding.summary for finding in findings if finding.basis == PLANNING_BASIS), _rows_summary(failed, head)
    )
    try:
        planning = ticket.schedule_planning(parent_task=task, intent=f"{marker}\n{summary}")
    except InvalidTransitionError:
        logger.warning("planning-rows hold on ticket %s at %s minted no planning task", ticket.pk, head, exc_info=True)
        return ""
    if marker in planning.execution_reason:
        ticket.merge_extra(
            set_keys={
                PLANNING_HANDOFF_KEY: {
                    "planning_task": planning.pk,
                    "phase": "reviewing",
                    "reason": (
                        f"{RUBRIC_GRADING_MARKER}planning-rows-hold@{head}\n"
                        f"Self-review after the plan was amended for the standing planning HOLD at {head}. The code "
                        "is unchanged since that head: grade only the rubric rows the HOLD names, and answer that "
                        "HOLD in hold_dispositions."
                    ),
                }
            }
        )
    return ""


def _planning_task_minted(ticket: Ticket, marker: str) -> bool:
    return ticket.tasks.filter(phase__in=phase_spellings("planning"), execution_reason__contains=marker).exists()

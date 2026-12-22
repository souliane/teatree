"""What the recorder refuses in a reviewing result before it writes, asked of the same code the recorder runs."""

from dataclasses import dataclass
from typing import TYPE_CHECKING, cast

from teatree.agents.envelope_aliases import normalize_envelope_aliases
from teatree.agents.envelope_refusal import MALFORMED_RUBRIC_GRADES_PREFIX
from teatree.agents.result_schema_review import review_verdict_of
from teatree.agents.review_nit_policy import normalize_review_envelope
from teatree.agents.review_rubric_recorder import rubric_coverage_error
from teatree.core.merge.ticket_resolution import gated_ticket_for_review_task
from teatree.core.modelkit.phase_tools import ENVELOPE_VERDICT_PHASES
from teatree.core.modelkit.phases import normalize_phase
from teatree.core.models import Finding, ReviewVerdict, Rubric, RubricError, Task
from teatree.core.models.finding_standard import none_blocking
from teatree.core.models.review_target import review_target_for_task, unattachable_verdict_refusal
from teatree.core.models.rubric_planning_rows import review_grading_scope
from teatree.core.review.review_plan import plan_for_task

if TYPE_CHECKING:
    from teatree.agents.result_schema import AgentResultBlob, ReviewVerdictEnvelope
    from teatree.core.models.rubric_grading_rules import GradingScope
    from teatree.core.models.types import RubricGrade


@dataclass(frozen=True, slots=True)
class ReviewOutputCheck:
    """The grade rules a reviewing verdict must meet, read once so a Stop hook can ask without a query.

    A pre-PR self-review binds to no pull request, so the recorder asks only its coverage: ``pre_open`` is that
    half. The per-grade rules join once a pull request exists. A merge_safe verdict over a FAIL row is no problem
    here: the recorder records it as a HOLD.
    """

    scope: "GradingScope | None"
    carried: frozenset[int]
    pre_open: bool = False

    @classmethod
    def reading(
        cls, rubric: Rubric | None, *, carried: frozenset[int] = frozenset(), pre_open: bool = False
    ) -> "ReviewOutputCheck":
        return cls(review_grading_scope(rubric), carried, pre_open=pre_open)

    @classmethod
    def for_task(cls, task: Task, *, phase: str) -> "ReviewOutputCheck | None":
        if normalize_phase(phase or task.phase) not in ENVELOPE_VERDICT_PHASES:
            return None
        if (target := review_target_for_task(task)) is None:
            if unattachable_verdict_refusal(task):
                return None
            return cls.reading(Rubric.objects.active_for_ticket(task.ticket), pre_open=True)
        ticket = gated_ticket_for_review_task(task)
        rubric = Rubric.objects.active_for_ticket(ticket) if ticket is not None else None
        plan = plan_for_task(task, create=False)
        carried = plan.valid_carried(task, target.head_sha) if plan is not None else frozenset()
        return cls.reading(rubric, carried=carried)

    def problems(self, envelope: "ReviewVerdictEnvelope") -> "tuple[list[RubricGrade], list[str]]":
        """The normalised grades and every rule the verdict's grade set breaks, first refusal first."""
        returned = envelope.get("rubric_grades")
        unverified = review_verdict_of(envelope) == ReviewVerdict.Verdict.UNVERIFIED
        try:
            grades = [] if self.scope is None or unverified else Rubric.normalize_grades(returned)
        except RubricError as exc:
            return [], [f"{MALFORMED_RUBRIC_GRADES_PREFIX}{exc}"]
        problems = [
            ""
            if unverified
            else rubric_coverage_error(
                self.scope, grades, returned=returned, carried=self.carried, pre_open=self.pre_open
            ),
        ]
        if not self.pre_open and self.scope is not None:
            problems.extend(
                f"{MALFORMED_RUBRIC_GRADES_PREFIX}{refusal}"
                for grade in grades
                if (refusal := self.scope.grade_refusal(grade))
            )
        return grades, [problem for problem in problems if problem]

    def refusal(self, result: "AgentResultBlob") -> str:
        envelope = normalize_envelope_aliases(result).get("review_verdict")
        if not isinstance(envelope, dict):
            return ""
        normalized = normalize_review_envelope(cast("ReviewVerdictEnvelope", envelope), opened=not self.pre_open)
        return "; ".join(self.problems(normalized)[1])

    def second_look(self, result: "AgentResultBlob") -> str:
        """The blockers a hold rests on when its reviewer showed none of them, listed; empty in any other case."""
        envelope = normalize_envelope_aliases(result).get("review_verdict")
        if not isinstance(envelope, dict) or str(envelope.get("gh_verify_result")).strip().lower() == "failed":
            return ""
        normalized = normalize_review_envelope(cast("ReviewVerdictEnvelope", envelope), opened=not self.pre_open)
        findings = [Finding.from_dict(row) for row in normalized.get("findings") or []]
        if review_verdict_of(normalized) != ReviewVerdict.Verdict.HOLD or not none_blocking(findings):
            return ""
        return "\n".join(f"- {finding.describe()}" for finding in findings if finding.unproved_blocker)

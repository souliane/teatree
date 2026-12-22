"""Validate and apply review rubric grades at a recorded head."""

import dataclasses
from typing import TYPE_CHECKING, cast
from urllib.parse import urlsplit

from teatree.agents.envelope_refusal import MALFORMED_RUBRIC_GRADES_PREFIX
from teatree.agents.result_schema_review import review_verdict_of
from teatree.core.models import Finding, ReviewVerdict, Rubric, RubricCriterion
from teatree.core.models.finding_standard import DESCRIPTION_ROW_BASIS, RUBRIC_ROW_BASIS, FindingKind
from teatree.core.models.rubric_grading_rules import DEFERRED_ROW_RULE, GRADE_FAILED, grade_shape
from teatree.core.review.rubric_regrade import grades_the_description
from teatree.utils.url_slug import pr_ref_from_url

if TYPE_CHECKING:
    from teatree.agents.result_schema import ReviewVerdictEnvelope
    from teatree.core.models.rubric_grading_rules import GradingScope
    from teatree.core.models.types import RubricGrade


@dataclasses.dataclass(frozen=True)
class ReviewGrading:
    rubric: Rubric | None
    grades: "list[RubricGrade]"
    carried: frozenset[int]
    prior_head: str

    def apply(self, *, identity: str, head: str, pr_url: str = "") -> None:
        if self.rubric is None:
            return
        ref = pr_ref_from_url(pr_url)
        origin = urlsplit(pr_url)
        repository = f"{origin.scheme}://{origin.netloc}/{ref.slug}" if ref else ""
        self.rubric.apply_grades(
            [{**grade, "repository": repository} for grade in self.grades],
            grader_identity=identity,
            reviewed_sha=head,
            require_text_hash=True,
        )
        if self.carried and self.prior_head:
            pks = {str(pk) for pk in self.rubric.criteria.filter(ordinal__in=self.carried).values_list("pk", flat=True)}
            Rubric.carry_grades(self.rubric.ticket, from_head=self.prior_head, to_head=head, only=pks)


def _returned_grades_phrase(returned: object) -> str:
    if returned is None:
        return 'you returned no "rubric_grades" at all'
    if isinstance(returned, list):
        return f'your "rubric_grades" carried {len(returned)} grade(s)'
    return f'your "rubric_grades" was a {type(returned).__name__}, not a JSON array'


def rubric_coverage_error(
    scope: "GradingScope | None",
    grades: "list[RubricGrade]",
    *,
    returned: object,
    carried: frozenset[int] = frozenset(),
    pre_open: bool = False,
) -> str:
    """Refuse a verdict that leaves any criterion of *scope*'s rubric ungraded, or ``""``.

    ORDERING IS LOAD-BEARING, which is why this runs BEFORE any write.
    ``ReviewVerdict.record`` retires the per-head claim and releases the review lock in
    the same transaction that records the verdict — so a verdict written over a
    half-graded rubric leaves nothing to re-arm review, while the done-gate goes on
    refusing the merge for the PENDING criterion. The head is then unmergeable forever.

    A ticket with no rubric, and a PR no ticket owns, owe no grades at all: that is
    byte-for-byte the subject ``core.merge.ticket_gates`` already skips, and widening it
    here would refuse a colleague's PR the merge gate never grades.
    """
    if scope is None:
        return ""
    ungraded = [ordinal for ordinal in scope.ungraded_ordinals(grades) if ordinal not in carried]
    if not ungraded:
        return ""
    named = ", ".join(f"#{ordinal}" for ordinal in ungraded)
    refusal = (
        f"{MALFORMED_RUBRIC_GRADES_PREFIX}criteria {named} of ticket {scope.ticket_pk} are ungraded "
        f"({_returned_grades_phrase(returned)}) — "
        f"a verdict that leaves a criterion PENDING records nothing, because recording it would retire "
        f"this head's review claim while the done-gate still refuses the merge, leaving the head "
        f"unmergeable with no reviewer left to re-arm. You are the independent verifier: grade EVERY "
        f"criterion and return the verdict again, as "
        f'"rubric_grades": [{grade_shape(pre_open=pre_open)}] '
        f"— a PASS cites the test that proves it, a FAIL needs no citation"
    )
    return f"{refusal}. {DEFERRED_ROW_RULE}" if pre_open else refusal


def failed_ordinals_under_merge_safe(
    scope: "GradingScope | None", envelope: "ReviewVerdictEnvelope", grades: "list[RubricGrade]"
) -> list[int]:
    """The criteria a ``merge_safe`` envelope grades FAIL; empty without a rubric, which stamps no grade."""
    if scope is None or review_verdict_of(envelope) != ReviewVerdict.Verdict.MERGE_SAFE:
        return []
    return sorted(grade["ordinal"] for grade in grades if grade["status"].strip().lower() == GRADE_FAILED)


def held_envelope(envelope: "ReviewVerdictEnvelope", *findings: Finding) -> "ReviewVerdictEnvelope":
    """*envelope* as a HOLD that also carries *findings*; a HOLD takes no ``hold_dispositions``."""
    held = {key: value for key, value in envelope.items() if key != "hold_dispositions"}
    held.update(
        verdict=ReviewVerdict.Verdict.HOLD,
        findings=[*envelope.get("findings", []), *(finding.as_dict() for finding in findings)],
    )
    return cast("ReviewVerdictEnvelope", held)


def hold_for_unmet_rows(
    scope: "GradingScope", envelope: "ReviewVerdictEnvelope", grades: "list[RubricGrade]", failed: list[int]
) -> "ReviewVerdictEnvelope":
    """A ``merge_safe`` verdict over FAIL rows, as a HOLD with one blocking finding per row.

    A HOLD is what the reviewer's own grades support, and each unmet criterion becomes a blocking
    finding carrying its text, so the ticket is reworked from it. The finding restates a plan row, so it is
    marked as the factory's own and stays off the merge request.
    """
    texts = dict(RubricCriterion.objects.filter(rubric_id=scope.rubric_pk).values_list("ordinal", "text"))
    rationales = {grade["ordinal"]: grade.get("rationale", "").strip() for grade in grades}
    description_fix = (
        " The row grades the MR description, not the code: replace the description with "
        f"`t3 <overlay> ticket pr-description {scope.ticket_pk} --body <text>`; the code needs no change for it."
    )
    about_the_description = {
        ordinal for ordinal in failed if grades_the_description(scope.planning_rows, ordinal, texts.get(ordinal, ""))
    }
    findings = (
        Finding(
            severity="major",
            kind=FindingKind.BLOCKING,
            basis=DESCRIPTION_ROW_BASIS if ordinal in about_the_description else RUBRIC_ROW_BASIS,
            summary=(
                f"Acceptance criterion #{ordinal} is graded FAIL under a merge_safe verdict, so the review is "
                f"recorded as a HOLD. "
                f"Criterion: {texts.get(ordinal, '')} Reviewer's rationale: {rationales[ordinal] or 'none given'}"
                + (description_fix if ordinal in about_the_description else "")
            ),
        )
        for ordinal in failed
    )
    return held_envelope(envelope, *findings)

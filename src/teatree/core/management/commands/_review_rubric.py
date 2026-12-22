from typing import cast

from teatree.agents.result_schema_review import ReviewVerdictEnvelope
from teatree.agents.review_planning_hold import hold_for_failed_rows
from teatree.agents.review_rubric_recorder import ReviewGrading, rubric_coverage_error
from teatree.core.management.commands._rubric_commands import parse_grades
from teatree.core.merge.ticket_resolution import related_gated_tickets, resolve_gated_ticket
from teatree.core.models import Rubric, RubricError, Ticket
from teatree.core.models.finding_standard import Finding
from teatree.core.models.rubric_planning_rows import review_grading_scope


def prepare_grading(*, slug: str, pr_id: int, payload: str, ticket: Ticket | None) -> ReviewGrading:
    owner = resolve_gated_ticket(slug=slug, pr_id=pr_id)
    if owner is None:
        msg = "rubric grades require a ticket owning this pull request"
        raise RubricError(msg)
    if ticket is not None and ticket.pk not in {row.pk for row in related_gated_tickets(slug=slug, pr_id=pr_id)}:
        msg = "the supplied ticket does not belong to this pull request"
        raise RubricError(msg)
    rubric = Rubric.objects.active_for_ticket(owner)
    if rubric is None:
        msg = f"ticket {owner.pk} has no rubric to grade"
        raise RubricError(msg)
    grades = parse_grades(payload)
    scope = rubric.grading_scope()
    if error := rubric_coverage_error(scope, grades, returned=grades):
        raise RubricError(error)
    return ReviewGrading(rubric=rubric, grades=grades, carried=frozenset(), prior_head="")


def graded_review(
    grading: ReviewGrading | None, *, verdict: str, findings: list[Finding], head: str
) -> ReviewVerdictEnvelope:
    """The verdict and findings a hand-recorded review carries once its grades are read, as the recorder reads them."""
    envelope = cast("ReviewVerdictEnvelope", {"verdict": verdict, "findings": [row.as_dict() for row in findings]})
    if grading is None:
        return envelope
    return hold_for_failed_rows(review_grading_scope(grading.rubric), envelope, grading.grades, head=head)


def graded_returned_review(
    envelope: ReviewVerdictEnvelope, *, slug: str, pr_id: int, head: str
) -> ReviewVerdictEnvelope:
    """A returned envelope whose grades are not stamped, held over its own FAIL rows as the recorder holds it."""
    owner = resolve_gated_ticket(slug=slug, pr_id=pr_id)
    scope = review_grading_scope(Rubric.objects.active_for_ticket(owner) if owner is not None else None)
    if scope is None:
        return envelope
    return hold_for_failed_rows(scope, envelope, Rubric.normalize_grades(envelope.get("rubric_grades")), head=head)

from dataclasses import dataclass, replace
from functools import partial
from typing import TYPE_CHECKING, cast

from teatree.agents.envelope_refusal import MALFORMED_REVIEW_VERDICT_PREFIX
from teatree.agents.result_schema_review import review_envelope_shape_error, review_verdict_of
from teatree.agents.review_envelope_nits import review_comment_refusal, with_postable_nits
from teatree.agents.review_nit_policy import normalize_review_envelope
from teatree.agents.review_output_check import ReviewOutputCheck
from teatree.agents.review_planning_hold import hold_for_failed_rows
from teatree.agents.review_rubric_recorder import ReviewGrading
from teatree.core.gates.integration_review_gate import integration_review_refusal
from teatree.core.merge.ticket_resolution import resolve_gated_ticket
from teatree.core.modelkit.phase_tools import ENVELOPE_VERDICT_PHASES, VERDICT_REVIEW_PHASES
from teatree.core.modelkit.phases import normalize_phase
from teatree.core.modelkit.task_failure_taxonomy import REVIEW_UNRECORDABLE_PREFIX, WRONG_HEAD_RETRY_PREFIX
from teatree.core.models import ReviewVerdict, Rubric
from teatree.core.models.review_checkout import head_conflict, pre_open_head
from teatree.core.models.review_target import review_target_for_task, unattachable_verdict_refusal
from teatree.core.review.review_plan import plan_for_task
from teatree.core.review.verdict_head_binding import HeadBinding, resolve_verdict_head
from teatree.utils.git_replay import asked
from teatree.utils.pr_ref import PrRef

if TYPE_CHECKING:
    from teatree.agents.result_schema import AgentResultBlob, ReviewVerdictEnvelope
    from teatree.core.models import Task, Ticket
    from teatree.core.models.review_target import ReviewTarget
    from teatree.core.models.types import RubricGrade


@dataclass(frozen=True, slots=True)
class PreparedReview:
    target: "ReviewTarget"
    envelope: "ReviewVerdictEnvelope"
    ticket: "Ticket | None"
    grading: ReviewGrading


@dataclass(frozen=True, slots=True)
class ReviewPreparation:
    review: PreparedReview | None = None
    refusal: str = ""
    moved: "tuple[ReviewTarget, str] | None" = None


def prepare_review_envelope(
    task: "Task", result: "AgentResultBlob", *, phase: str, target: "ReviewTarget | None" = None
) -> ReviewPreparation:
    phase = normalize_phase(phase or task.phase)
    raw = result.get("review_verdict")
    if phase not in VERDICT_REVIEW_PHASES or not isinstance(raw, dict):
        return ReviewPreparation()
    envelope = cast("ReviewVerdictEnvelope", raw)
    if shape_error := review_envelope_shape_error(envelope):
        return ReviewPreparation(refusal=f"{MALFORMED_REVIEW_VERDICT_PREFIX}{shape_error}")

    explicit = target is not None
    if target is None:
        target = review_target_for_task(task)
        if target is None:
            refusal = unattachable_verdict_refusal(task) or _pre_open_refusal(task, result, envelope, phase=phase)
            return ReviewPreparation(refusal=refusal)
        binding = _bind_head(target, envelope)
        if binding.error:
            if binding.superseded:
                return ReviewPreparation(refusal=binding.error, moved=(target, binding.retry_head))
            refusal = (
                f"{WRONG_HEAD_RETRY_PREFIX}{binding.retry_head}; {binding.error}"
                if binding.retry_head
                else binding.error
            )
            return ReviewPreparation(refusal=refusal)
        target = replace(target, head_sha=binding.head)

    ticket = gated_ticket(target) if phase in ENVELOPE_VERDICT_PHASES else None
    rubric = Rubric.objects.active_for_ticket(ticket) if ticket is not None else None
    plan = (
        None
        if explicit
        else asked(f"review plan:{task.pk}:{target.head_sha}", lambda: plan_for_task(task, create=False))
    )
    carried = plan.valid_carried(task, target.head_sha) if plan is not None else frozenset()
    envelope, grades, grading_error = _graded_envelope(
        ReviewOutputCheck.reading(rubric, carried=carried), normalize_review_envelope(envelope), head=target.head_sha
    )
    grading = ReviewGrading(rubric, grades, carried, plan.delta.prior_head if plan is not None else "")
    refusal = head_conflict(
        ticket or task.ticket, target.slug, target.head_sha, envelope.get("reviewed_heads")
    ) or _integration_refusal(ticket, result, envelope)
    if not refusal:
        envelope = asked(
            f"review nit wording:{task.pk}:{target.head_sha}",
            partial(with_postable_nits, envelope, task=task, ticket=ticket, target=target),
        )
        refusal = grading_error or asked(
            f"review comment check:{task.pk}:{target.head_sha}",
            partial(review_comment_refusal, envelope, task=task, ticket=ticket, target=target),
        )
    result["review_verdict"] = envelope
    return ReviewPreparation(PreparedReview(target, envelope, ticket, grading), refusal)


def gated_ticket(target: "ReviewTarget") -> "Ticket | None":
    return resolve_gated_ticket(slug=target.slug, pr_id=target.pr_id)


def _integration_refusal(ticket: "Ticket | None", result: "AgentResultBlob", envelope: "ReviewVerdictEnvelope") -> str:
    if ticket is None or review_verdict_of(envelope) != ReviewVerdict.Verdict.MERGE_SAFE:
        return ""
    return integration_review_refusal(ticket, result.get("integration_review"), envelope.get("reviewed_heads"))


def _graded_envelope(
    check: ReviewOutputCheck, envelope: "ReviewVerdictEnvelope", *, head: str
) -> "tuple[ReviewVerdictEnvelope, list[RubricGrade], str]":
    grades, problems = check.problems(envelope)
    if problems:
        return envelope, grades, problems[0]
    return hold_for_failed_rows(check.scope, envelope, grades, head=head), grades, ""


def _pre_open_refusal(task: "Task", result: "AgentResultBlob", envelope: "ReviewVerdictEnvelope", *, phase: str) -> str:
    ticket = task.ticket
    rubric = Rubric.objects.active_for_ticket(ticket) if phase in ENVELOPE_VERDICT_PHASES else None
    envelope = normalize_review_envelope(envelope, opened=False)
    head = str(envelope.get("reviewed_sha") or "")
    envelope, _, grading_error = _graded_envelope(ReviewOutputCheck.reading(rubric, pre_open=True), envelope, head=head)
    result["review_verdict"] = envelope
    return (
        pre_open_head(ticket, head, task=task, heads=envelope.get("reviewed_heads")).refusal
        or _integration_refusal(ticket, result, envelope)
        or grading_error
    )


def _bind_head(target: "ReviewTarget", envelope: "ReviewVerdictEnvelope") -> HeadBinding:
    if not target.head_sha and not target.bind_live_head:
        return HeadBinding(
            error=(
                f"{REVIEW_UNRECORDABLE_PREFIX}review verdict cannot be persisted: this review is answerable for "
                f"{target.slug}#{target.pr_id} but no pull request head is recorded for it, so the "
                "verdict would bind to no tree and no merge guard could ever read it"
            )
        )
    asserted = str(envelope.get("reviewed_sha") or "").strip()
    pr = PrRef(slug=target.slug, pr_id=target.pr_id, host_kind=target.host_kind)
    return asked(
        f"review head:{pr}:{target.head_sha}:{asserted}",
        lambda: resolve_verdict_head(asserted=asserted, dispatch_head=target.head_sha, pr=pr),
    )

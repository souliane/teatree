"""Record a reviewing task's returned ``review_verdict`` envelope server-side.

The orchestrator half of the headless review lane, split out of
:mod:`teatree.agents.attempt_recorder` so the verdict seam has its own home. A
reviewer RETURNS a typed verdict rather than writing the row itself — maker≠checker
reserves the write for a different actor — and this module is that actor: it binds the
verdict to the head the review was DISPATCHED for, records it, and reports a refusal as
a string the caller turns into a failed task.
"""

import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, cast

from django.db import transaction

from teatree.agents.envelope_refusal import MALFORMED_RUBRIC_GRADES_PREFIX
from teatree.agents.fix_record_recorder import fix_record_refusal
from teatree.agents.hold_disposition_recorder import record_hold_dispositions
from teatree.agents.result_schema import AgentResultBlob, ReviewVerdictEnvelope
from teatree.agents.result_schema_review import review_verdict_of
from teatree.agents.review_checks_contradiction_latch import latch_checks_contradiction
from teatree.agents.review_context_recorder import anti_vacuity_gap, warned_anti_vacuity_gap
from teatree.agents.review_envelope_preparation import gated_ticket, prepare_review_envelope
from teatree.agents.review_planning_hold import route_planning_hold
from teatree.agents.review_publication import ReviewPublication, publish_recorded_review
from teatree.agents.review_rubric_recorder import ReviewGrading
from teatree.core.gates.integration_review_gate import integration_review_repos
from teatree.core.gates.merge_critic_arm import arm_for_recorded_review
from teatree.core.gates.rubric_gate import clear_honesty_escalation_on_pass
from teatree.core.merge.ticket_resolution import gated_ticket_for_review_task
from teatree.core.modelkit.phase_tools import ENVELOPE_VERDICT_PHASES, VENUE_LIMIT_PHASES
from teatree.core.modelkit.phases import normalize_phase
from teatree.core.modelkit.task_failure_taxonomy import OUTAGE_PREFIX, VENUE_LIMIT_PREFIX, WRONG_HEAD_RETRY_PREFIX
from teatree.core.models import (
    ChecksContradictionError,
    Finding,
    PendingChecksError,
    ReviewEvidence,
    ReviewHoldDispositionError,
    ReviewVerdict,
    ReviewVerdictError,
    RoundMetric,
    Rubric,
    RubricError,
    Task,
)
from teatree.core.models.auto_review_dispatch import AutoReviewDispatch
from teatree.core.models.review_evidence import ReviewEvidenceError
from teatree.core.models.review_target import (
    AWAITING_CHECKS_KEY,
    MOVED_REVIEW_RETRY_HEADS_KEY,
    ReviewTarget,
    review_target_for_task,
    unattachable_verdict_refusal,
    verdict_at,
)
from teatree.core.models.reviewer_identity import (
    is_independent_reviewer_identity,
    is_non_reviewer_role,
    normalize_reviewer_identity,
)
from teatree.core.models.reviewer_lanes import assigned_reviewer_identity, reviewer_lane
from teatree.core.review.diff_scope_probe import changed_file_set_for_findings
from teatree.core.review.head_workflow_runs import live_checks_at
from teatree.core.review.live_head import live_head_at
from teatree.core.review.mr_outcome import ApprovalState, outcome_record, stamp
from teatree.core.review.nit_lane import NitLaneError
from teatree.utils.git_replay import asked


def review_head_mismatch_refusal(task: Task, result: AgentResultBlob, *, phase: str) -> str:
    if "review_head_mismatch" not in result:
        return ""
    if normalize_phase(phase or task.phase) not in ENVELOPE_VERDICT_PHASES or "review_verdict" in result:
        return "review_head_mismatch requires a reviewing phase without a verdict"
    mismatch = result["review_head_mismatch"]
    if not isinstance(mismatch, dict) or not all(
        isinstance(mismatch.get(key), str) and mismatch[key].strip() for key in ("observed_sha", "reason")
    ):
        return "review_head_mismatch requires observed_sha and reason"
    target = review_target_for_task(task)
    if target is None:
        return unattachable_verdict_refusal(task)
    live = live_head_at(slug=target.slug, pr_id=target.pr_id, host_kind=target.host_kind)
    if live.unreadable or not live.sha:
        return f"{OUTAGE_PREFIX} review head mismatch; live pull request head could not be read"
    return f"{WRONG_HEAD_RETRY_PREFIX}{live.sha}; checkout resolved to {mismatch['observed_sha']}: {mismatch['reason']}"


def review_venue_limit_refusal(task: Task, result: AgentResultBlob, *, phase: str) -> str:
    if "review_venue_limit" not in result:
        return ""
    if normalize_phase(phase or task.phase) not in VENUE_LIMIT_PHASES or "review_verdict" in result:
        return "review_venue_limit requires a venue-limit phase without review_verdict"
    limit = result["review_venue_limit"]
    reasons = limit.get("limits") if isinstance(limit, dict) else None
    if (
        not isinstance(reasons, list)
        or not reasons
        or not all(isinstance(reason, str) and reason.strip() for reason in reasons)
    ):
        return "review_venue_limit requires nonempty limits"
    return VENUE_LIMIT_PREFIX + "; ".join(reasons)


def settle_review_venue_limit(task: Task, error: str) -> None:
    if not error.startswith(VENUE_LIMIT_PREFIX):
        return
    target = review_target_for_task(task)
    if target is None or not target.head_sha:
        return
    ticket = gated_ticket_for_review_task(task) or task.ticket
    RoundMetric.objects.settle(
        kind=RoundMetric.Kind.REVIEW, ticket=ticket, subject=target.head_sha, outcome="venue_limit"
    )


if TYPE_CHECKING:
    from teatree.core.modelkit.forge_readability import LiveChecksRead
    from teatree.core.models.types import FixRecord


logger = logging.getLogger(__name__)

#: Stamped on the attempt result of a recorded run with the lane its row went under, so the run is counted once.
RECORDED_LANE_KEY = "recorded_lane"


def record_returned_review_envelope(
    task: Task,
    result: AgentResultBlob,
    *,
    phase: str,
    target: ReviewTarget | None = None,
    schedule_publication: Callable[["ReviewPublication"], None] | None = None,
) -> str:
    """Record a reviewing task's returned ``review_verdict`` server-side.

    The orchestrator half of the headless review lane: a Bash-denied reviewer
    RETURNS a typed ``review_verdict``; this records the ``ReviewVerdict`` (which
    resolves the per-MR :class:`MRReviewLock`) — maker≠checker holds because THIS
    actor is not the author. Returns an error string when the verdict is malformed, the
    reviewer identity is a maker/loop role, the reviewer's self-asserted head diverges
    from the dispatch head, the returned ``rubric_grades`` leave a criterion ungraded, or
    the recorded row is unreachable by read-back (the caller fails the task so the block
    surfaces), else ``""``.

    The reviewer is ALSO the rubric's only automatic grader: it is the independent
    verifier the done-gate requires, and it is the one actor that has read the tree. So
    the verdict and the grades land in ONE transaction — see :func:`_record_verdict_and_grades`
    for why that ordering is load-bearing.

    An author's pre-PR self-review stays on its task attempt but is normalised and checked like any other, so
    its refusals land while the reviewer can still correct them. *target* binds a stored self-review to the
    pull request it was adopted for (:mod:`teatree.agents.self_review_adoption`). A non-reviewing phase, or a
    result without a ``review_verdict``, is a no-op. Any other verdict that reaches no pull request, or cannot
    persist on the one it reaches, fails loudly.
    """
    preparation = prepare_review_envelope(task, result, phase=phase, target=target)
    if preparation.moved is not None:
        _retire_moved_review(task, *preparation.moved)
    if (review := preparation.review) is None:
        return preparation.refusal
    envelope, target, rubric = review.envelope, review.target, review.grading.rubric
    if review.ticket is not None and review_verdict_of(envelope) == ReviewVerdict.Verdict.MERGE_SAFE:
        warned_anti_vacuity_gap(review.ticket, result.get("anti_vacuity"))
    refusal, recorded = preparation.refusal, None
    if not refusal:
        refusal, recorded = _record_verdict_and_grades(
            task, result, envelope=envelope, target=target, grading=review.grading
        )
    if not refusal and AWAITING_CHECKS_KEY in result:
        stamp(
            result,
            "approval",
            outcome_record(ApprovalState.NOT_ATTEMPTED, "the checks still run; the approval waits for them"),
        )
        return ""
    refusal = (
        refusal
        or _settle_recorded_verdict(task, target, rubric=rubric, outcome=review_verdict_of(envelope))
        or route_planning_hold(task, envelope, head=target.head_sha)
    )
    if not refusal and recorded is not None:
        publication = ReviewPublication(
            verdict_id=recorded.pk,
            ticket_id=(gated_ticket(target) or task.ticket).pk,
            host_kind=target.host_kind,
            pr_url=target.pr_url,
        )
        if schedule_publication is None:
            publish_recorded_review(task, result, publication)
        else:
            schedule_publication(publication)
    return refusal


def _recorded_reviewer_identity(target: ReviewTarget, envelope: "ReviewVerdictEnvelope") -> str:
    """Which identity the verdict lands under — the returned one, or the dispatch's.

    A returned identity the gate cannot admit is REPLACED, not refused: the dispatch already
    named one, so discarding a finished review over the agent's spelling buys nothing.
    An admitted identity is kept verbatim, so two genuine reviewers at one head stay two rows
    and a second reviewer cannot overwrite the first one's hold. A maker/review-authoring role
    is kept too — that is the agent declaring itself the author, which no dispatch may overrule,
    and ``ReviewVerdict.record`` still refuses it. The per-PR identity is never kept: a review of a head with
    a standing hold is assigned another, and the per-PR one is the one those holds were recorded under.
    """
    returned = str(envelope.get("reviewer_identity") or "").strip()
    per_pr = normalize_reviewer_identity(assigned_reviewer_identity(target.pr_id))
    if (
        returned
        and normalize_reviewer_identity(returned) != per_pr
        and (is_independent_reviewer_identity(returned) or is_non_reviewer_role(returned))
    ):
        return returned
    return target.assigned_reviewer_identity()


def _record_verdict_and_grades(
    task: Task,
    result: AgentResultBlob,
    *,
    envelope: ReviewVerdictEnvelope,
    target: ReviewTarget,
    grading: ReviewGrading,
) -> tuple[str, ReviewVerdict | None]:
    """Write the verdict and the rubric grades in ONE transaction, or return the refusal.

    The single atomic is the point. ``ReviewVerdict.record`` retires the per-head claim
    and releases the review lock alongside the row, so a grade refused AFTER it would
    leave a verdict standing over an ungradeable rubric with nothing left to re-arm.
    Rolling all four back together is what keeps a refused grade re-dispatchable.

    The grader identity and the SHA are the verdict's OWN — the same string the row is
    recorded under, and the head the verdict BOUND to (the dispatch head, or the live head
    the branch advanced to) rather than the reviewer's raw assertion, so a grade can never
    vouch for a tree the verdict does not.
    """
    fix_record = result.get("fix_record")
    ticket = gated_ticket(target)
    if fix_record is not None and (refusal := fix_record_refusal(fix_record)):
        return refusal, None
    merge_safe = review_verdict_of(envelope) == ReviewVerdict.Verdict.MERGE_SAFE
    unverified = review_verdict_of(envelope) == ReviewVerdict.Verdict.UNVERIFIED
    raw_findings = envelope.get("findings", [])
    findings = (
        [Finding.from_dict(item) for item in raw_findings if isinstance(item, dict)]
        if isinstance(raw_findings, list)
        else []
    )
    identity = _recorded_reviewer_identity(target, envelope)
    anti_vacuity = result.get("anti_vacuity")
    integration_review = result.get("integration_review")
    try:
        with transaction.atomic():
            proof_ticket = ticket or (task.ticket if task.ticket.role == task.ticket.Role.AUTHOR else None)
            if (
                proof_ticket is not None
                and merge_safe
                and isinstance(anti_vacuity, dict)
                and not anti_vacuity_gap(anti_vacuity)
            ):
                proof_ticket.record_anti_vacuity_attestation(
                    target.head_sha,
                    str(anti_vacuity.get("ac_coverage", "")),
                    [str(node) for node in anti_vacuity.get("proven_tests", [])],
                    no_new_tests=anti_vacuity.get("no_new_tests") is True,
                )
            if ticket is not None and merge_safe and fix_record is not None:
                ticket.record_fix_record(cast("FixRecord", fix_record))
            recorded = ReviewVerdict.record(
                pr_id=target.pr_id,
                slug=target.slug,
                reviewed_sha=target.head_sha,
                verdict=review_verdict_of(envelope),
                reviewer_identity=identity,
                findings=findings,
                evidence_gaps=envelope.get("evidence_gaps"),
                gh_verify_result=str(envelope.get("gh_verify_result") or "green"),
                blast_class=str(envelope.get("blast_class") or "logic"),
                ticket=ticket or task.ticket,
                lock_holder=target.lock_holder,
                changed_files=asked(
                    f"review diff:{target.host_kind}:{target.slug}:{target.pr_id}:{target.head_sha}",
                    lambda: changed_file_set_for_findings(findings, slug=target.slug, pr_id=target.pr_id),
                ),
                merge_result_retake=bool(envelope.get("merge_result_retake")),
                live_checks=_read_review_checks,
                task=task,
            )
            arm_for_recorded_review(recorded)
            _require_verdict_read_back(target)
            record_hold_dispositions(recorded, envelope)
            if (
                ticket is not None
                and integration_review_repos(ticket)
                and merge_safe
                and isinstance(integration_review, dict)
            ):
                ReviewEvidence.record(
                    ticket=ticket,
                    kind=ReviewEvidence.Kind.INTEGRATION_REVIEW,
                    reviewer_identity=identity,
                    verdict=review_verdict_of(envelope),
                    head_sha=target.head_sha,
                    repos=[str(repo) for repo in integration_review.get("repos", [])],
                    reviewed_heads=cast("dict[str, str]", envelope.get("reviewed_heads") or {}),
                )
            if not unverified:
                grading.apply(identity=identity, head=target.head_sha, pr_url=target.pr_url)
    except (ReviewVerdictError, NitLaneError, ReviewHoldDispositionError, ReviewVerdict.DoesNotExist) as exc:
        # The one refusal class a re-dispatch can never satisfy at this head is latched;
        # every other one names something the next reviewer could get right, so it keeps
        # the ordinary retry. The discrimination is the EXCEPTION TYPE — the raise site
        # itself — never the message text a reword would detach this from.
        if isinstance(exc, ChecksContradictionError):
            latch_checks_contradiction(target, task=task, reason=str(exc))
        refusal = (
            _await_checks(result, target) if isinstance(exc, PendingChecksError) else _RECORDING_REFUSED.format(exc)
        )
        return refusal, None
    except RubricError as exc:
        return f"{MALFORMED_RUBRIC_GRADES_PREFIX}{exc}", None
    except ReviewEvidenceError as exc:
        return f"integration review recording refused: {exc}", None
    result[RECORDED_LANE_KEY] = reviewer_lane(identity)
    return "", recorded


def _read_review_checks(*, slug: str, head_sha: str) -> "LiveChecksRead":
    return asked(f"review checks:{slug}:{head_sha}", lambda: live_checks_at(slug=slug, head_sha=head_sha))


_RECORDING_REFUSED = "review verdict recording refused: {}"


def _await_checks(result: AgentResultBlob, target: ReviewTarget) -> str:
    result[AWAITING_CHECKS_KEY] = {
        "slug": target.slug,
        "pr_id": target.pr_id,
        "head_sha": target.head_sha,
        "host_kind": target.host_kind,
    }
    return ""


def _settle_recorded_verdict(task: Task, target: ReviewTarget, *, rubric: "Rubric | None", outcome: str) -> str:
    """After a recorded verdict: rebind the claim, clear a satisfied escalation, and prove the row reads back."""
    _rebind_claim_to_recorded_head(task, target)
    if rubric is not None and rubric.is_fully_passed_at(target.head_sha):
        clear_honesty_escalation_on_pass(rubric.ticket)
    error = _unpersisted_verdict_error(target)
    if not error:
        RoundMetric.objects.settle(
            kind=RoundMetric.Kind.REVIEW,
            ticket=gated_ticket(target) or task.ticket,
            subject=target.head_sha,
            outcome=outcome,
        )
    return error


def _retire_moved_review(task: Task, target: ReviewTarget, retry_head: str) -> None:
    """Retire the claim for a head the PR has advanced past, so review re-arms at the new one.

    Scoped to the dispatch ledger on purpose: it is the only per-head claim the PR sweep
    re-arms, so superseding the per-head marker would release a review lock nothing re-takes.
    """
    if target.armed_by is not AutoReviewDispatch:
        return
    with transaction.atomic():
        AutoReviewDispatch.mark_superseded(slug=target.slug, pr_id=target.pr_id, head_sha=target.claim_head_sha)
        if retry_head:
            task.ticket.merge_extra(merge_into_dicts={MOVED_REVIEW_RETRY_HEADS_KEY: {retry_head: str(task.pk)}})


def _rebind_claim_to_recorded_head(task: Task, target: ReviewTarget) -> None:
    """Point whatever key the resolver reads at the head the verdict landed on; no-op when unmoved.

    ``ReviewVerdict.record`` retires the claim keyed on the RECORDED head, which is not the
    pinned one once the branch advanced — so without this the spent claim stays in flight and
    the landed-work guard keeps looking up a tree nobody ended up reviewing.

    Both resolver keys are stamped, because :func:`review_target_for_task` reads a different
    one on each path and only the dispatch path carried a writer: on a verdict-review task
    holding no dispatch row the verdict landed at the live head while
    ``extra["reviewed_sha"]`` still named the pinned one, so the resolver re-read a tree the
    row is not on and the system could not find its own verdict.
    """
    if target.head_sha == target.claim_head_sha or target.bind_live_head:
        return
    if target.armed_by is AutoReviewDispatch:
        AutoReviewDispatch.mark_recorded_at(
            slug=target.slug,
            pr_id=target.pr_id,
            head_sha=target.claim_head_sha,
            recorded_head_sha=target.head_sha,
        )
        return
    task.ticket.bind_review_head(target.head_sha)


def _unpersisted_verdict_error(target: ReviewTarget) -> str:
    """Refuse a recording the consumers' own lookup cannot find, or ``""``.

    The write reporting success is not the same fact as the row being readable under the
    key the merge guard and the landed-work guard query, and only a read-back distinguishes
    them. Without it a reviewing task completed exit 0 over a verdict that reached nothing —
    indistinguishable from a review that ran and approved.
    """
    if verdict_at(target) is not None:
        return ""
    return (
        f"review verdict recorded but not persisted: no verdict is readable for "
        f"{target.slug}#{target.pr_id} at the reviewed head {target.head_sha[:8]} on read-back, so "
        f"nothing downstream can see this judgement"
    )


def _require_verdict_read_back(target: ReviewTarget) -> None:
    if refusal := _unpersisted_verdict_error(target):
        raise ReviewVerdictError(refusal)

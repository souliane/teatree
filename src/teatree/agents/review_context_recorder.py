"""Persist the reviewing agent's retrieved source context before phase completion."""

import logging
from typing import cast

from teatree.agents.envelope_refusal import REVIEW_CONTEXT_REFUSAL_PREFIX, returned_block_refusal
from teatree.agents.result_schema import AgentResultBlob
from teatree.core.gates.review_context_gate import missing_review_context_fields
from teatree.core.modelkit.phases import normalize_phase
from teatree.core.modelkit.task_failure_taxonomy import ANTI_VACUITY_REFUSAL_PREFIX, MISSING_ANTI_VACUITY_REFUSAL
from teatree.core.models import Task, Ticket
from teatree.core.models.review_checkout import pre_open_head
from teatree.core.models.review_target import review_target_for_task
from teatree.core.models.self_review import SelfReview
from teatree.core.models.ticket_evidence import (
    anti_vacuity_is_complete,
    anti_vacuity_problems,
    recorded_anti_vacuity_attestation,
)
from teatree.core.models.types import AntiVacuityAttestation, ReviewContext

logger = logging.getLogger(__name__)

#: A head the attestation cannot bind to is no envelope slip, so it stays outside the reviewer's corrective retry.
_UNBOUND_REFUSAL_PREFIX = "anti-vacuity head binding recording refused: "
_GAP_WARNING = "anti-vacuity proof not recorded, so the merge gate still asks for it: "


def anti_vacuity_gap(raw: object) -> str:
    """Why a returned ``anti_vacuity`` block proves nothing, naming each key — ``""`` when it does."""
    if not isinstance(raw, dict):
        return MISSING_ANTI_VACUITY_REFUSAL
    problems = anti_vacuity_problems(AntiVacuityAttestation(**raw))
    return returned_block_refusal(ANTI_VACUITY_REFUSAL_PREFIX, "anti_vacuity", raw, problems) if problems else ""


def warned_anti_vacuity_gap(ticket: Ticket, raw: object) -> bool:
    """Whether *raw* proves nothing; the gap is then logged and noted on *ticket* instead of refusing the result."""
    if not (gap := anti_vacuity_gap(raw)):
        return False
    warning = f"{_GAP_WARNING}{gap.removeprefix(ANTI_VACUITY_REFUSAL_PREFIX)}"
    logger.warning("Ticket %s: %s", ticket.pk, warning)
    ticket.append_context(warning)
    return True


def _record_author_anti_vacuity(task: Task, result: AgentResultBlob) -> str:
    """Bind the maker's self-review proof to the head its MR ships from; a HOLD owes none, it ships nothing.

    A tested ticket moves on only with a proof, so where it holds none a missing one goes back to the reviewer.
    """
    ticket = task.ticket
    review = SelfReview.of_task(task, result)
    # A published review records its proof with the verdict, once the forge has bound the head.
    recorded_elsewhere = ticket.role != ticket.Role.AUTHOR or review_target_for_task(task) is not None
    if recorded_elsewhere or (review and not review.passed) or not ticket.has_shippable_diff():
        return ""
    raw = result.get("anti_vacuity")
    holds_one = anti_vacuity_is_complete(recorded_anti_vacuity_attestation(ticket))
    if review and ticket.state == Ticket.State.TESTED and not holds_one and (gap := anti_vacuity_gap(raw)):
        return gap
    if warned_anti_vacuity_gap(ticket, raw):
        return ""
    attestation = cast("AntiVacuityAttestation", raw)
    bound = pre_open_head(
        ticket, review.reviewed_sha if review else "", task=task, heads=dict(review.reviewed_heads) if review else {}
    )
    if bound.refusal:
        return bound.refusal
    if not bound.sha:
        return f"{_UNBOUND_REFUSAL_PREFIX}ticket has no dispatch worktree to bind to a head SHA"
    task.ticket.record_anti_vacuity_attestation(
        bound.sha,
        str(attestation["ac_coverage"]),
        [str(node) for node in attestation.get("proven_tests", [])],
        no_new_tests=attestation.get("no_new_tests") is True,
    )
    return ""


def record_returned_review_context(task: Task, result: AgentResultBlob, *, phase: str) -> str:
    if normalize_phase(phase or task.phase) != "reviewing":
        return ""
    if result.get("needs_user_input") is True:
        # A blocked reviewer has no verdict to attest. Task completion parks for
        # input instead of advancing the reviewing transition.
        return ""
    raw = result.get("review_context")
    if not isinstance(raw, dict):
        return f"{REVIEW_CONTEXT_REFUSAL_PREFIX}missing review_context (work_item, documents, analysis)"
    context = ReviewContext(
        work_item=str(raw.get("work_item", "")),
        documents=raw.get("documents", []),
        analysis=str(raw.get("analysis", "")),
    )
    if missing := missing_review_context_fields(context):
        return returned_block_refusal(
            REVIEW_CONTEXT_REFUSAL_PREFIX, "review_context", raw, [f"missing {', '.join(missing)}"]
        )
    attestation_error = _record_author_anti_vacuity(task, result)
    if attestation_error:
        return attestation_error
    task.ticket.record_review_context(context["work_item"], context["documents"], context["analysis"])
    return ""

"""Bounded corrective instructions for failed phase attempts."""

import json
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial

from teatree.core.gates.integration_review_gate import INCOMPLETE_INTEGRATION_REVIEW
from teatree.core.modelkit.phases import normalize_phase
from teatree.core.modelkit.task_failure_taxonomy import (
    ANTI_VACUITY_REFUSAL_PREFIX,
    VENUE_LIMIT_PREFIX,
    WRONG_HEAD_RETRY_PREFIX,
    is_comment_check_refusal,
)
from teatree.core.models import Task
from teatree.core.models.auto_review_dispatch import build_review_contract
from teatree.core.models.critic_dispatch import CRITIC_PHASE
from teatree.core.models.merge_clear import is_commit_sha
from teatree.loop.transient_requeue_halt import _latest_attempt

CORRECTIVE_PHASES = frozenset({"coding", "debugging"})
CORRECTIVE_MARKER = "[auto-corrective-retry]"
ANTI_VACUITY_CORRECTIONS = 2
COMMENT_CHECK_CORRECTIONS = 3


@dataclass(frozen=True, slots=True)
class _CountedRefusal:
    """A review refusal a rewrite lifts: which errors are of its kind, the notes one task earns, and its note."""

    of_its_kind: Callable[[str], bool]
    notes: int
    note: Callable[[str], str]

    def left(self, task: Task) -> bool:
        return sum(self.of_its_kind(attempt.error) for attempt in task.attempts.effective()) <= self.notes


def _is_anti_vacuity_refusal(error: str) -> bool:
    return error.startswith(ANTI_VACUITY_REFUSAL_PREFIX)


def _anti_vacuity_note(error: str) -> str:
    from teatree.agents.envelope_contract import anti_vacuity_instruction

    return anti_vacuity_instruction(error)


def _comment_check_note(error: str) -> str:
    return f"Revise the refused review comment, validate it against the current diff, and retry: {error}"


_COUNTED_REVIEW_REFUSALS = (
    _CountedRefusal(_is_anti_vacuity_refusal, ANTI_VACUITY_CORRECTIONS, _anti_vacuity_note),
    _CountedRefusal(partial(is_comment_check_refusal, rewordable=True), COMMENT_CHECK_CORRECTIONS, _comment_check_note),
)


def _counted_review_refusal(task: Task, error: str) -> _CountedRefusal | None:
    if normalize_phase(task.phase) != "reviewing":
        return None
    return next((kind for kind in _COUNTED_REVIEW_REFUSALS if kind.of_its_kind(error)), None)


def refusal_correction_left(task: Task, error: str) -> bool:
    """Whether *error* is a counted review refusal whose kind the task's own refusals have not spent its notes on."""
    return (counted := _counted_review_refusal(task, error)) is not None and counted.left(task)


def corrective_note(task: Task, error: str) -> str | None:
    """The emit-the-envelope instruction *task* earns, or ``None`` if it must escalate.

    The RUNNER-side ``no_result_envelope`` refusal is a pure output-FORMAT failure, so
    it is corrective on ANY phase where ``ProseSummaryPolicy.allowed`` is False:
    ``debugging`` (already in :data:`CORRECTIVE_PHASES`) plus every no-evidence,
    non-prose-exempt phase outside it (``architectural_review``, ``bughunt``, ``e2e``).
    A RECORDER-side refusal on any phase but ``reviewing`` earns one correction too, a note
    quoting the refusal, so the agent sees which keys were refused and why. A ``reviewing``
    run earns it for invalid JSON or misnamed, misplaced, or malformed envelope keys;
    a withheld verdict is still a judgement to surface. A refused ``anti_vacuity`` block earns
    :data:`ANTI_VACUITY_CORRECTIONS` notes and a review comment the comment check refused
    :data:`COMMENT_CHECK_CORRECTIONS`, each counted from the task's own attempts whatever other correction
    it already spent. A ``critic_reviewing`` run earns one for NIT text the comment checks refused.
    The reopened row resumes its conversation.
    ``None`` for a genuine defect or a spent retry.
    """
    from teatree.agents.envelope_contract import corrective_instruction, refused_envelope_instruction
    from teatree.agents.envelope_refusal import is_no_envelope_refusal, is_recorder_refusal, is_review_shape_refusal

    phase = normalize_phase(task.phase)
    if (counted := _counted_review_refusal(task, error)) is not None:
        return counted.note(error) if counted.left(task) else None
    if CORRECTIVE_MARKER in task.execution_reason:
        return None
    note: str | None = None
    if phase == CRITIC_PHASE and is_comment_check_refusal(error, rewordable=True):
        note = (
            f"Revise the refused NIT once and return the complete critic_verdict again, every item and point: {error}. "
            "A NIT summary must pass the comment check, or it is kept as a note; "
            "for example write a decorator as `@override` in backticks, since a bare @name reads as a person."
        )
    elif phase == "reviewing" and (retry := _review_retry(task, error)):
        note = retry
    elif specific := _specific_refusal_note(phase, error):
        note = specific
    elif is_no_envelope_refusal(error):
        note = corrective_instruction(task.phase)
    elif phase != "reviewing" and is_recorder_refusal(error):
        note = f"Correct the recorded refusal once and return the complete result envelope: {error}"
    elif phase == "reviewing" and is_review_shape_refusal(error):
        note = refused_envelope_instruction(error)
    return note


def _review_retry(task: Task, error: str) -> str | None:
    if error.startswith(VENUE_LIMIT_PREFIX):
        return "Retry this review on another venue; the previous venue could not complete it."
    if head := wrong_head_retry_head(error):
        return (
            f"Retry the review once at the live pull request head {head}. "
            f"Run `t3 review checkout {task.ticket.issue_url} --sha {head}` and verify HEAD. "
            "If checkout still resolves elsewhere, return review_head_mismatch with the observed SHA."
        )
    if error.startswith(INCOMPLETE_INTEGRATION_REVIEW):
        attempt = _latest_attempt(task)
        if attempt is not None and isinstance(attempt.result, dict):
            verdict = attempt.result.get("review_verdict")
            if isinstance(verdict, dict):
                return (
                    f"{error}. Complete the review and return the full envelope. Saved verdict: {json.dumps(verdict)}"
                )
    return None


def _specific_refusal_note(phase: str, error: str) -> str | None:
    from teatree.agents.attempt_recorder import DIRTY_CHECKOUT_PREFIX
    from teatree.agents.envelope_contract import corrective_instruction
    from teatree.agents.envelope_refusal import (
        is_owner_stop_refusal,
        is_rubric_grades_refusal,
        is_unparseable_envelope_refusal,
    )

    if error.startswith(DIRTY_CHECKOUT_PREFIX):
        return (
            f"Your completion was refused because the checkout holds uncommitted tracked changes ({error}). "
            "In the same checkout, commit the changes that belong to this work and discard the ones that do not, "
            "then return the complete result envelope."
        )
    if is_unparseable_envelope_refusal(error):
        if phase in CORRECTIVE_PHASES:
            return corrective_instruction(phase)
        return (
            f"Your result envelope was refused ({error}). Re-emit the complete result envelope "
            "as one valid JSON object, nothing after it."
        )
    if is_owner_stop_refusal(error):
        return (
            f"Your owner question was refused ({error}). Unless only the owner can make this decision, decide it "
            "yourself from the standing rules and a recorded owner grant, and finish the work; if only the owner "
            "can, return the complete "
            "result envelope with a card within those limits, plain JSON, nothing after it."
        )
    if phase == "reviewing" and is_rubric_grades_refusal(error):
        return (
            f"Your rubric grades were refused ({error}). Grade every criterion listed under TICKET RUBRIC "
            "as it reads now, then return the whole rubric_grades array and complete result envelope."
        )
    return None


def retry_review_contract(task: Task, head: str) -> str:
    dispatch = task.auto_review_dispatches.order_by("-pk").first()  # ty: ignore[unresolved-attribute]
    if dispatch is None:
        return task.execution_reason
    args = {"slug": dispatch.slug, "pr_id": dispatch.pr_id, "pr_url": dispatch.pr_url}
    previous = build_review_contract(**args, head_sha=dispatch.head_sha)
    current = build_review_contract(**args, head_sha=head)
    return task.execution_reason.replace(previous, current)


def wrong_head_retry_head(error: str) -> str:
    if not error.startswith(WRONG_HEAD_RETRY_PREFIX):
        return ""
    head = error.removeprefix(WRONG_HEAD_RETRY_PREFIX).partition(";")[0].strip().lower()
    return head if is_commit_sha(head) else ""

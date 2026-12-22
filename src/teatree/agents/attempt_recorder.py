"""Record an agent result envelope back onto a ``Task`` as a ``TaskAttempt``.

The single contract for turning a structured agent result into a terminal
``Task`` outcome, shared by two callers. ``run_agent`` is the detached
``claude -p`` subprocess path (now reserved for genuinely headless, non-loop
work). ``manage.py task record-attempt`` is the in-session ``/loop`` slot path:
after the slot's ``Agent`` sub-agent returns, the slot hands the same result
envelope here so an INTERACTIVE phase task completes (and the ticket advances)
exactly as the agent path would have.

Both go through :func:`record_result_envelope`, so the schema-key check, the
phase-evidence gate, the usage stamping, and the
``complete`` / ``fail`` decision live in ONE place and cannot drift between
the two dispatch backends.
"""

import dataclasses
from copy import copy, deepcopy
from functools import partial

from django.db import transaction
from django.utils import timezone

from teatree.agents.action_verification import action_verification_error
from teatree.agents.attempt_usage import AttemptUsage, usage_fields, with_transport_records
from teatree.agents.coding_result_salvage import salvage_coding_result
from teatree.agents.envelope_aliases import normalize_envelope_aliases
from teatree.agents.envelope_extra_keys import with_dropped_keys, without_unexpected_review_keys
from teatree.agents.envelope_refusal import NO_ENVELOPE_ERROR
from teatree.agents.landing_verification import (
    UNCOMMITTED_CHANGES_ERROR,
    e2e_spec_unexecuted_error,
    landing_verification_error,
)
from teatree.agents.outage_classifier import outage_signature
from teatree.agents.owner_stop_salvage import salvageable_refusal, withhold_refused_stop, without_owner_stop
from teatree.agents.plan_artifact_recorder import record_returned_plan
from teatree.agents.reactive_envelope_recorders import record_reactive_envelopes
from teatree.agents.result_effects import ResultEffects
from teatree.agents.result_envelope_shape import result_keys_error
from teatree.agents.result_schema import AgentResultBlob, check_evidence
from teatree.agents.result_schema_owner_stop import owner_stop_refusal
from teatree.agents.returned_envelope_recorder import record_returned_envelopes
from teatree.agents.review_envelope_recorder import (
    review_head_mismatch_refusal,
    review_venue_limit_refusal,
    settle_review_venue_limit,
)
from teatree.agents.review_unrecorded_outcome import ReviewOutcomeUnbindableError, record_unrecorded_review_outcome
from teatree.agents.runner_interruption import _record_failure as record_run_failure
from teatree.agents.runner_result import ResultEnvelopeError
from teatree.agents.staged_work import WORKER_COMMIT_KEY, WorkerCommit, commit_staged_work
from teatree.agents.unpublished_work import prepare_publication, stamp_publication
from teatree.core.answering.earlier_answers import earlier_answer_problem
from teatree.core.answering.work_intent import missing_work_item_error
from teatree.core.modelkit.db_retry import wait_out_locked_writes
from teatree.core.modelkit.owner_decision import ADMIN_KEPT_DECISIONS, owner_decision
from teatree.core.modelkit.owner_stop_misfits import MisfitAction, owner_stop_misfit
from teatree.core.modelkit.phase_tools import VERDICT_REVIEW_PHASES
from teatree.core.modelkit.phases import normalize_phase
from teatree.core.modelkit.question_card import QuestionCard
from teatree.core.modelkit.task_failure_taxonomy import OUTAGE_PREFIX, PLAN_STALE_PREFIX, REVIEW_UNRECORDABLE_PREFIX
from teatree.core.models import (
    DirtyWorktreeError,
    LeaseLostError,
    NoCurrentPlanError,
    ReviewCompletionRefusedError,
    SessionCommand,
    Task,
    TaskAttempt,
)
from teatree.core.models.check_first import unanswered_checks_error
from teatree.core.models.critic_dispatch import CriticDispatch as _CriticDispatch
from teatree.core.models.critic_verdict import CRITIC_EVIDENCE_UNAVAILABLE_PREFIX as _CRITIC_EVIDENCE_UNAVAILABLE_PREFIX
from teatree.core.models.git_outside_the_lock import GitReadsUnsettledError, settle_reading_git_first
from teatree.core.models.merge_clear import is_commit_sha
from teatree.core.models.question_text import needs_input_marker
from teatree.core.models.review_target import review_target_for_task
from teatree.core.models.scanner_fault import ScannerFault
from teatree.core.models.task_attempt import work_started_at
from teatree.core.models.task_cancel_source import CANCELLED_ROW
from teatree.core.models.task_claim_identity import locked_run_task
from teatree.core.models.task_testing_gate import refused_testing_result
from teatree.core.models.ticket_worktree_checks import WorktreeProbeUnverifiableError, collect_dirty_worktree_paths


def _earlier_answer_refusal(task: Task, result: AgentResultBlob) -> str:
    if result.get("needs_user_input") is not True or (card := QuestionCard.from_envelope(result)) is None:
        return ""
    reason = str(result.get("user_input_reason", ""))
    problem = earlier_answer_problem(task.ticket_id, card, reason, needs_input_marker(task.ticket_id, reason))
    return owner_stop_refusal(problem) if problem else ""


def _normalized_result(task: Task, result: AgentResultBlob, phase: str) -> tuple[AgentResultBlob, list[str]]:
    result, dropped_keys = without_unexpected_review_keys(normalize_envelope_aliases(result), phase or task.phase)
    taken = SessionCommand.objects.filter(task=task, outcome__in=SessionCommand.TAKEN_IN_PLACE).order_by("pk")
    operator_inputs = list(taken.values_list("text", flat=True))
    if operator_inputs or "operator_inputs" in result:
        result = {**result, "operator_inputs": operator_inputs}
    return result, dropped_keys


def _note_unanswered_operator_inputs(task: Task, result: AgentResultBlob) -> None:
    """An input the run took but does not name in its decisions is noted on its ticket, never left silent."""
    raw = result.get("decisions")
    decisions = " ".join(str(decision) for decision in raw) if isinstance(raw, list) else ""
    command_ids = SessionCommand.objects.filter(task=task, outcome__in=SessionCommand.TAKEN_BY_LIVE_SESSION)
    if unanswered := [key for key in command_ids.values_list("command_id", flat=True) if key not in decisions]:
        task.ticket.append_context(
            f"task {task.pk} took operator input {', '.join(unanswered)} and its result does not say it followed it"
        )


@wait_out_locked_writes()
def record_result_envelope(
    task: Task,
    result: AgentResultBlob,
    *,
    phase: str = "",
    usage: AttemptUsage | None = None,
    envelope_parsed: bool | ResultEnvelopeError = True,
) -> TaskAttempt:
    """Record *result* as a ``TaskAttempt`` and drive the ``Task`` to terminal.

    Validation order: the measured key-drift aliases are normalized
    (:mod:`teatree.agents.envelope_aliases`) → keys outside the schema dropped on a review phase
    (:mod:`teatree.agents.envelope_extra_keys`) → schema-key check → routed push-credential fault
    (coding/debugging only) → OUTAGE check → ACTION check
    (an acting phase must have touched a tool) → per-phase evidence gate →
    LANDING check (coding/debugging must have committed) → the PLAN record (a planning
    envelope whose plan is refused fails the attempt, never the recorder) —
    a failure on any records a FAILED attempt and fails the task (``exit_code=0``
    so it reads as a clean refusal, not a crash). The action check runs BEFORE the
    evidence gate so a toolless run never reaches coding salvage
    (:mod:`teatree.agents.action_verification`). The landing check compares the
    ticket worktree to its dispatch head so a coder that reported ``files_modified`` while
    nothing was committed (the yield-without-landing stall) lands FAILED with a
    ``landing_unverified`` diagnostic — which the bounded auto-requeue sweep then
    retries-if-transient / escalates, instead of the ticket FSM silently
    advancing over unlanded work. The
    outage check runs BEFORE the evidence gate so an outage death that happens
    to carry evidence (the "API error laundered as a completion" class) still
    lands FAILED with the diagnostic signature, never COMPLETED — the ticket FSM
    must not advance over work an outage interrupted.

    *envelope_parsed* is ``True`` for a parsed blob, ``False`` for prose with no
    JSON, or a :class:`ResultEnvelopeError` for malformed JSON. The latter two
    keep their distinct diagnostics after the evidence gate and coding salvage.
    On success the attempt is
    COMPLETED and ``task.complete`` fires, auto-advancing the ticket FSM (a
    ``needs_user_input`` result completes the task too — ``_advance_ticket`` then
    schedules the interactive follow-up rather than firing the phase
    transition).
    """
    usage = usage or AttemptUsage()
    judge = partial(pre_record_verdict, task, result, phase=phase, usage=usage, envelope_parsed=envelope_parsed)
    verdict = judge()
    worker_commit = (
        commit_staged_work(task, verdict.checked.result, phase=phase)
        if verdict.checked.error.startswith(UNCOMMITTED_CHANGES_ERROR)
        else None
    )
    try:
        if worker_commit is not None:
            verdict = judge()
            verdict.checked.result[WORKER_COMMIT_KEY] = worker_commit.sha
        attempt = _record_judged(task, verdict, phase=phase, usage=usage, envelope_parsed=envelope_parsed)
    except LeaseLostError as exc:
        if worker_commit is not None:
            worker_commit.take_back()
        if Task.objects.filter(CANCELLED_ROW, pk=task.pk).exists():
            raise  # the cancel settled the row; the worker records the interruption beside it
        return record_run_failure(task, error=str(exc), result=verdict.checked.result, usage=usage)
    except BaseException:
        if worker_commit is not None:
            worker_commit.take_back()
        raise
    if worker_commit is not None and attempt.error:
        _take_back_refused(attempt, worker_commit)
    return attempt


def _take_back_refused(attempt: TaskAttempt, worker_commit: WorkerCommit) -> None:
    """A refused result keeps no worker commit; one that cannot be taken back is named on the attempt."""
    if standing := worker_commit.take_back():
        attempt.error = f"{attempt.error}; {standing}"
        attempt.save(update_fields=["error"])
        return
    attempt.result = {key: value for key, value in (attempt.result or {}).items() if key != WORKER_COMMIT_KEY}
    attempt.save(update_fields=["result"])


def _record_judged(
    task: Task,
    verdict: "PreRecordVerdict",
    *,
    phase: str,
    usage: AttemptUsage,
    envelope_parsed: bool | ResultEnvelopeError,
) -> TaskAttempt:
    checked, refusal, stop, dropped_keys = verdict.checked, verdict.salvaged_refusal, verdict.stop, verdict.dropped_keys
    result = checked.result
    if checked.error:
        return _record_checked_failure(task, checked, dropped_keys=dropped_keys, usage=usage)
    if dropped_keys:
        result = {**result, "dropped_result_keys": dropped_keys}
    publication = prepare_publication(task, phase=phase)
    prepared = result
    ended_at = timezone.now()

    def save() -> TaskAttempt:
        result = deepcopy(prepared)
        effects = ResultEffects(task, result, phase)
        _note_unanswered_operator_inputs(task, result)
        error = record_returned_envelopes(
            task, result, phase=phase, envelope_parsed=envelope_parsed, schedule_review=effects.review
        )
        if not error:
            error = record_returned_plan(task, result, phase=phase, schedule_checkout=effects.provision)
        if error:
            return _record_failure(task, error=error, result=result, usage=usage)
        record_reactive_envelopes(
            task, result, phase=phase, schedule_answer=effects.answer, schedule_digest=effects.digest
        )
        stamp_publication(task, result, publication)
        recorded_result = with_transport_records(result, usage)
        saved = TaskAttempt.objects.create(
            task=task,
            started_at=work_started_at(task),
            ended_at=ended_at,
            exit_code=0,
            result=recorded_result,
            pending_effects=effects.pending,
            **usage_fields(usage),
        )
        SessionCommand.objects.filter(task=task, outcome="queued").update(outcome="accepted_new_turn")
        _stamp_unverified_review_outcome(task, phase=phase, attempt=saved, recorded_result=recorded_result)
        effects.after_commit(saved)
        task.complete(result_artifact_path="")
        return saved

    claim = copy(task)
    try:
        attempt = settle_reading_git_first(task, save)
    except (
        NoCurrentPlanError,
        ReviewOutcomeUnbindableError,
        ReviewCompletionRefusedError,
        GitReadsUnsettledError,
    ) as exc:
        return _record_failure(claim, error=_refused_completion(exc), result=result, usage=usage)
    except DirtyWorktreeError:
        return _record_failure(claim, error=_dirty_checkout_reason(claim), result=result, usage=usage)
    if refusal and not attempt.error:
        withhold_refused_stop(task, stop, refusal)
    if attempt.pending_effects:
        attempt.refresh_from_db(fields=["result", "pending_effects"])
    return attempt


def _record_checked_failure(
    task: Task, checked: "_PreRecordCheck", *, dropped_keys: list[str], usage: AttemptUsage
) -> TaskAttempt:
    with transaction.atomic():
        if locked_run_task(task, allow_unclaimed=True) is None:
            msg = f"lease lost for task {task.pk}: the result arrived after its claim moved on"
            raise LeaseLostError(msg)
        _note_unanswered_operator_inputs(task, checked.result)
        if checked.error == _AUTOMATIC_REVIEW_PREFIX:
            return _record_automatic_review_refusal(task, checked.result, usage=usage)
        return _record_failure(
            task, error=with_dropped_keys(checked.error, dropped_keys), result=checked.result, usage=usage
        )


def _refused_completion(exc: Exception) -> str:
    if isinstance(exc, GitReadsUnsettledError):
        return str(exc)
    prefix = PLAN_STALE_PREFIX if isinstance(exc, NoCurrentPlanError) else REVIEW_UNRECORDABLE_PREFIX
    return f"{prefix}{exc}"


def _stamp_unverified_review_outcome(
    task: Task, *, phase: str, attempt: TaskAttempt, recorded_result: AgentResultBlob
) -> None:
    """Bind a prose-only verdict review's effective outcome onto the just-recorded attempt, or no-op."""
    unverified = record_unrecorded_review_outcome(task, phase=phase)
    if unverified is None:
        return
    recorded_result["review_verdict"] = {
        "verdict": unverified.verdict,
        "reviewed_sha": unverified.reviewed_sha,
        "evidence_gaps": unverified.evidence_gaps,
    }
    attempt.result = recorded_result
    attempt.save(update_fields=["result"])


_AUTOMATIC_REVIEW_PREFIX = "result_error: automatic approval review refused"


def _record_automatic_review_refusal(task: Task, result: AgentResultBlob, *, usage: AttemptUsage) -> TaskAttempt:
    previous = TaskAttempt.objects.effective().filter(task=task, error__startswith=_AUTOMATIC_REVIEW_PREFIX).exists()
    if previous:
        facts = result.get("user_input_checked")
        detail = str(facts[0]) if isinstance(facts, list) and facts else "refused command"
        ScannerFault.objects.record_failure(
            f"task:{task.pk}:permission", "HarnessPermission", f"Task {task.pk}, {task.phase}: {detail}"
        )
        return _record_failure(task, error=f"harness permission fault: {detail}", result=result, usage=usage)
    instruction = "Retry the refused command once in the background, then read its output."
    task.execution_reason = f"{task.execution_reason}\n{instruction}".strip()
    task.save(update_fields=["execution_reason"])
    return _record_failure(
        task,
        error=f"{_AUTOMATIC_REVIEW_PREFIX} a command; retry once in the background",
        result=result,
        usage=usage,
    )


@dataclasses.dataclass(frozen=True, slots=True)
class _PreRecordCheck:
    """The first refusal of the side-effect-free validation chain, and the result to record.

    ``result`` is the possibly-SALVAGED envelope: the coding salvage replaces a
    missing ``files_modified`` with the landed commit's paths, and the caller must
    record that envelope rather than the one it passed in.
    """

    error: str
    result: AgentResultBlob


@dataclasses.dataclass(frozen=True, slots=True)
class PreRecordVerdict:
    """What the recorder's side-effect-free chain decides about one result; the live check reads the same verdict."""

    checked: _PreRecordCheck
    salvaged_refusal: str
    stop: AgentResultBlob
    dropped_keys: list[str]

    @property
    def error(self) -> str:
        return self.checked.error


def pre_record_verdict(
    task: Task,
    result: AgentResultBlob,
    *,
    phase: str,
    usage: AttemptUsage,
    envelope_parsed: bool | ResultEnvelopeError,
) -> PreRecordVerdict:
    result, dropped_keys = _normalized_result(task, result, phase)
    check = partial(_check_before_recording, task, phase=phase, usage=usage, envelope_parsed=envelope_parsed)
    try:
        checked = check(result)
        stripped = (
            check(without_owner_stop(result))
            if salvageable_refusal(checked.error, result, phase or task.phase, ticket_id=task.ticket_id)
            else None
        )
    except WorktreeProbeUnverifiableError as exc:
        return PreRecordVerdict(_PreRecordCheck(exc.settlement_reason, result), "", result, dropped_keys)
    refusal, stop = (checked.error, result) if stripped is not None and not stripped.error else ("", result)
    return PreRecordVerdict(stripped if refusal and stripped is not None else checked, refusal, stop, dropped_keys)


def _check_before_recording(
    task: Task,
    result: AgentResultBlob,
    *,
    phase: str,
    usage: AttemptUsage,
    envelope_parsed: bool | ResultEnvelopeError,
) -> _PreRecordCheck:
    """Run the ordered refusal chain that precedes any recording side effect.

    Order is load-bearing and documented on :func:`record_result_envelope`. Split
    out so that function stays a short record-or-refuse decision over ONE verdict
    rather than a ladder of early returns.
    """
    misfit = owner_stop_misfit(result)
    if error := (
        (_AUTOMATIC_REVIEW_PREFIX if misfit is MisfitAction.BACKGROUND_RETRY else "")
        or result_keys_error(result, misfit)
        or _earlier_answer_refusal(task, result)
        or review_head_mismatch_refusal(task, result, phase=phase)
        or review_venue_limit_refusal(task, result, phase=phase)
        or (
            "result_error: routed agent access denied"
            if usage.route_candidate_index is not None and misfit is MisfitAction.ENVIRONMENT_FAILURE
            else ""
        )
    ):
        return _PreRecordCheck(error, result)

    signature = outage_signature(result)
    if signature:
        return _PreRecordCheck(f"{OUTAGE_PREFIX} {signature}", result)

    action_error = action_verification_error(phase or task.phase, tool_calls=usage.tool_calls)
    if action_error:
        return _PreRecordCheck(action_error, result)

    parse_error = str(envelope_parsed) if isinstance(envelope_parsed, ResultEnvelopeError) else ""
    unparsed_review = False
    if envelope_parsed is False and normalize_phase(phase or task.phase) in VERDICT_REVIEW_PHASES:
        unparsed_target = review_target_for_task(task)
        unparsed_review = unparsed_target is not None and is_commit_sha(unparsed_target.head_sha)
    evidence_error = (
        parse_error
        or ("" if unparsed_review else check_evidence(result, phase or task.phase))
        or _answering_work_item_error(task, result, phase)
    )
    if evidence_error:
        salvaged = salvage_coding_result(task, result, phase=phase)
        if salvaged is None:
            return _PreRecordCheck(evidence_error if envelope_parsed else NO_ENVELOPE_ERROR, result)
        result = salvaged

    owner_kept_stop = (
        result.get("needs_user_input") is True and owner_decision(result.get("user_input_kind")) in ADMIN_KEPT_DECISIONS
    )
    routed = usage.route_candidate_index is not None or usage.selected_harness not in {"", "claude_sdk"}
    landing_error = (
        ""
        if owner_kept_stop
        or (
            result.get("needs_user_input") is True
            and QuestionCard.from_envelope(result) is not None
            and not collect_dirty_worktree_paths(task.ticket, strict=True)
        )
        else landing_verification_error(task, phase=phase, result=result, routed=routed)
        or e2e_spec_unexecuted_error(task, phase=phase)
    )
    unanswered = (
        unanswered_checks_error(task.execution_reason, result)
        if normalize_phase(phase or task.phase) == "coding"
        else ""
    )
    return _PreRecordCheck(landing_error or unanswered or refused_testing_result(task, result, phase=phase), result)


def _answering_work_item_error(task: Task, result: AgentResultBlob, phase: str) -> str:
    """The answering phase's task-conditional evidence check — empty on every other phase."""
    if normalize_phase(phase or task.phase) != "answering":
        return ""
    return missing_work_item_error(task, result)


DIRTY_CHECKOUT_PREFIX = "recording refused: the ticket's checkout holds uncommitted tracked changes"


def _dirty_checkout_reason(task: Task) -> str:
    try:
        dirty = len(collect_dirty_worktree_paths(task.ticket))
    except Exception:  # noqa: BLE001 — the count is a courtesy; the refusal stands without it
        dirty = 0
    counted = f" in {dirty} worktree(s)" if dirty else ""
    return (
        f"{DIRTY_CHECKOUT_PREFIX}{counted}, so the phase did not advance. They are kept as they are: commit them "
        "(or discard what is not part of the change), then return the result again."
    )


def _record_failure(
    task: Task,
    *,
    error: str,
    result: AgentResultBlob | None = None,
    usage: AttemptUsage | None = None,
) -> TaskAttempt:
    attempt = record_run_failure(task, exit_code=0, error=error, result=result, usage=usage)
    if attempt.late_interruption:
        return attempt
    settle_review_venue_limit(task, error)
    if error.startswith(_CRITIC_EVIDENCE_UNAVAILABLE_PREFIX):
        _CriticDispatch.rearm_unverified(task)
    return attempt

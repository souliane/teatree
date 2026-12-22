"""Needs-user-input handoff over ``Task`` — park the question, resume on answer.

The model-touching half of the headless ask-loop (souliane/teatree#headless
question routing): when an agent returns ``needs_user_input`` and STOPS,
:func:`park_for_user_input` records the question on the lane that can reach the
user, and :func:`resume_on_answer` re-queues a headless continuation
once the owner's answer lands. Split out of ``task.py`` (which is at its module-health
LOC cap) — the thin ``Task`` call sites delegate here. The functions take a
``Task`` so they stay free of model-class state, mirroring ``task_repair.py``.
"""

import logging
from functools import partial
from typing import TYPE_CHECKING, cast

from django.db import transaction
from django.db.models import Q

from teatree.core.modelkit.answer_text import owner_words, stops_here
from teatree.core.modelkit.card_option import Recommendation
from teatree.core.modelkit.gate_registry import get_resolver
from teatree.core.modelkit.owner_action import read_action
from teatree.core.modelkit.owner_decision import is_agent_card_marker
from teatree.core.modelkit.phases import phase_spellings
from teatree.core.modelkit.question_card import QuestionCard, match_action_option
from teatree.core.models.acting_admin import acting_admin_for
from teatree.core.models.deferred_question import DeferredQuestion, DeferredQuestionError
from teatree.core.models.errors import TaskIrrelevantError, TaskMintRefusedError, TicketWaitingError
from teatree.core.models.plan_decision import refuse_coordinating_mint, refuse_non_work_item_mint, refuse_unplanned_mint
from teatree.core.models.question_subject import finished_subject_reason
from teatree.core.models.question_text import needs_input_marker
from teatree.core.models.session import Session
from teatree.core.models.task import Task
from teatree.core.models.task_part import TaskPart
from teatree.core.models.ticket import Ticket
from teatree.core.models.ticket_start_record import refuse_unapproved_start

if TYPE_CHECKING:
    from teatree.core.models.task_mint_result import MintResult

_DEFAULT_REASON = "Agent needs human input"

logger = logging.getLogger(__name__)
ACTING_ADMIN_PREFIX = "Every on-behalf action of this answer runs as admin "

#: What :func:`schedule_resume` STORES: the owner's answer, true on any conversation the retry
#: ends up carrying. The migration that back-filled ``session_continuation`` keys on this prefix.
RESUME_ANSWER_PREFIX = "The user answered your earlier question:"
CARD_DISCUSSION_PREFIX = "Owner card discussion "
OWNER_APPROVED_PREFIX = "Owner approved: "
APPROVED_STEP_PHASE = "pending_approved_step_phase"

#: What :func:`dispatch_reason` DERIVES: true only while the dispatch actually resumes. Storing it
#: froze it into the prompt, and a requeue that answered FRESH still told the agent to continue
#: from a decision point its new conversation has never seen.
RESUME_CONTINUATION_CLAUSE = "Continue from where you left off — do NOT restart the task from scratch."


def dispatch_reason(task: Task) -> str:
    """The prompt instruction a dispatch of *task* carries — the stored reason, made true for it."""
    reason = task.execution_reason
    if not reason.startswith(RESUME_ANSWER_PREFIX):
        return reason
    # Rows queued before the clause moved out of storage still carry it inline, so it is taken
    # off first: that both spares them a doubled sentence and applies the FRESH rule to them.
    answered = reason.replace(RESUME_CONTINUATION_CLAUSE, "").strip()
    if task.session_continuation == Task.SessionContinuation.FRESH:
        return answered
    return f"{answered} {RESUME_CONTINUATION_CLAUSE}"


def park_for_user_input(task: Task) -> None:
    """Park a ``needs_user_input`` STOP: an owner question only when it names an owner decision.

    A stop naming no :class:`AdminDecision` kind is recorded internal and resumes nothing. An owner
    question this ticket already asked resumes the task at once only through :func:`resume_on_answer`.
    """
    row = record_deferred_question(task)
    if row.parked_task_id != task.pk or not row.is_pending:
        resume_on_answer(row, task)


def _delegated(row: DeferredQuestion) -> bool:
    return (
        row.answered_at is not None
        and row.resolved_via == DeferredQuestion.ResolvedVia.AGENT
        and isinstance(row.evidence, dict)
        and isinstance(row.evidence.get("delegated"), dict)
    )


def resume_on_answer(row: DeferredQuestion, task: Task | None) -> Task | None:
    """Resume *task*, or own the approved step when none waits, iff the owner answered about an open subject.

    An answer an agent gave for the owner through ``apply_delegated`` resumes its waiting task and approves no step.
    """
    return _resume(row, task) if _takes_answer(row, task) else None


def resume_folded_waiter(row: DeferredQuestion, task: Task) -> bool:
    if not _takes_answer(row, task):
        return True
    resumed = _resume(row, task)
    return resumed is not None and resumed.execution_reason.startswith(_resume_reason(_answer_with_its_admin(row)))


def _takes_answer(row: DeferredQuestion, task: Task | None) -> bool:
    return (
        read_action(row.evidence) is None
        and (row.audience == DeferredQuestion.Audience.ADMIN_QUESTION or row.answered_by_an_admin)
        and (row.answered_on_owner_channel or (_delegated(row) and task is not None))
        and finished_subject_reason(row) is None
        and not stops_here(row.answer_text)
    )


def _resume(row: DeferredQuestion, task: Task | None) -> Task | None:
    try:
        return (
            _schedule_approved_step(row)
            if task is None
            else schedule_resume(task, answer=_answer_with_its_admin(row), question=row.question)
        )
    except TaskMintRefusedError:
        logger.warning("Answer to question %s kept; no task was started or resumed for it", row.pk)
        return None


def _answer_with_its_admin(row: DeferredQuestion) -> str:
    admin = acting_admin_for(row)
    return f"{row.answer_text}\n{ACTING_ADMIN_PREFIX}{admin}" if admin else row.answer_text


def _schedule_approved_step(row: DeferredQuestion) -> Task | None:
    """Own the step the owner approved on a card no task waits on: one named task on its ticket, once per card.

    Only a card an agent recorded through ``questions record`` and only its recommended option qualify: any other
    producer reads its own answer, and free text that picks no option or a declining answer approves nothing.
    The admin's own words after the label go into the step's reason.
    """
    if not is_agent_card_marker(row.dedupe_marker) or row.task_session_id is None:
        return None
    with transaction.atomic():
        locked = DeferredQuestion.objects.select_for_update().get(pk=row.pk)
        return _admit_approved_step(locked)


def _admit_approved_step(row: DeferredQuestion) -> Task | None:
    marker = f"owner-approved:{row.pk}"
    if row.task_session is None or not (reason := _approved_reason(row, marker)):
        return None
    ticket = Ticket.objects.select_for_update().get(pk=row.task_session.ticket_id)  # select-for-update: caller-atomic
    if existing := ticket.tasks.filter(execution_reason__endswith=marker).first():
        return existing
    if ticket.state in Ticket.finished_states():
        return None
    stored_phase = row.evidence.get(APPROVED_STEP_PHASE)
    last = ticket.newest_task() if stored_phase is None else None
    phase = last.phase if last is not None else stored_phase
    if not isinstance(phase, str):
        return None
    refuse_coordinating_mint(phase)
    candidate = Task(ticket=ticket, phase=phase, execution_reason=reason)

    def open_session() -> Session:
        return Session.objects.create(ticket=ticket, agent_id="owner-approved")

    try:
        minted = get_resolver("mint_task")(
            candidate, open_session=open_session, admin_message=ticket.is_standing_conversation()
        )
    except TicketWaitingError:
        pass
    else:
        result = cast("MintResult", minted)
        if result.outcome == "created":
            return result.task
    if stored_phase is None:
        row.evidence = {**row.evidence, APPROVED_STEP_PHASE: phase}
        row.save(update_fields=["evidence"])
    return None


def _approved_reason(row: DeferredQuestion, marker: str) -> str:
    option = match_action_option(row.options_json, row.answer_text)
    if option is None or not Recommendation.of(row.options_json).picks(option):
        return ""
    lines = [f"{OWNER_APPROVED_PREFIX}{row.question} -> {option.label}: {option.description}"]
    if words := owner_words(row.answer_text):
        lines.append(f"Owner's words: {words}")
    if admin := acting_admin_for(row):
        lines.append(f"{ACTING_ADMIN_PREFIX}{admin}")
    return "\n".join([*lines, marker])


def apply_deferred_approved_step(row: DeferredQuestion) -> bool:
    if not _takes_answer(row, None):
        return True
    try:
        return _admit_approved_step(row) is not None
    except TaskIrrelevantError:
        return True
    except TaskMintRefusedError:
        return False


def record_deferred_question(task: Task) -> DeferredQuestion:
    """Record a mirror-pending DeferredQuestion correlated to *task*.

    ``slack_ts``/``slack_channel`` stay empty so the tick-level poster scanner can mirror
    an owner row; ``run_id`` carries the resumable agent session and ``parked_task`` is the
    correlation a reply walks back to re-queue a headless resume. The audience comes from
    the envelope's ``user_input_kind``: without an owner decision the row is internal. The
    dedupe marker is keyed per ticket (owner question or internal park alike), so an identical
    question on a different ticket never collapses into this ticket's row.
    """
    last = task.attempts.effective().order_by("-pk").first()
    result = last.result if last else {}
    reason = str(result.get("user_input_reason", _DEFAULT_REASON)) if last else "Agent needs input"
    card = QuestionCard.from_envelope(result)
    record = partial(
        DeferredQuestion.record,
        reason,
        task_session=task.session,
        run_id=last.agent_session_id if last else "",
        dedupe_marker=needs_input_marker(task.ticket_id, reason),
        parked_task=task,
    )
    try:
        return record(card=card, composed=card is not None)
    except DeferredQuestionError as refused:
        if card is None:
            raise
        logger.warning("The stop of task %s is kept for the factory to decide, not the owner: %s", task.pk, refused)
        return record()


def _resume_reason(answer: str) -> str:
    return f"{RESUME_ANSWER_PREFIX} {answer}."


def schedule_resume(task: Task, *, answer: str, question: str = "") -> Task:
    """Re-queue a HEADLESS followup that resumes *task* with *answer*.

    Closes the headless ask-loop: the agent emitted ``needs_user_input`` and
    STOPPED, the question reached the user, and the reply now resumes the run.
    The followup is typed ``SessionContinuation.PARENT``, so ``resume_session_id``
    reads this task's captured SDK session — the agent CONTINUES from the
    decision point, it does not restart from scratch. The answer is prepended to
    the work prompt via ``execution_reason``; :func:`dispatch_reason` adds the
    continue-where-you-left-off instruction for as long as the retry really does.
    A parent whose conversation cannot be continued (:meth:`TaskAttempt.cannot_continue_its_conversation`)
    gets a FRESH child instead, whose reason also carries *question* so the new run knows what was answered.
    A pending card-discussion child absorbs the answer; a claimed one has already built its prompt, so a new
    resume child is created behind it.
    An active continuation already carrying this answer is reused. An
    implementing phase on a ticket with no plan decision raises ``NoPlanArtifactError``.
    """
    refuse_non_work_item_mint(task.ticket, phase=task.phase)
    reason = _resume_reason(answer)
    reason_with_question = f"{reason} The question was: {question}"
    discussion_context = f"{reason_with_question}. "
    existing = (
        task.child_tasks.filter(phase__in=phase_spellings(task.phase), status__in=Task.Status.active())
        .filter(
            Q(execution_reason__in=[reason, reason_with_question, f"{reason} {RESUME_CONTINUATION_CLAUSE}"])
            | Q(execution_reason__startswith=f"{discussion_context}{CARD_DISCUSSION_PREFIX}")
        )
        .first()
    )
    if existing is not None:
        return existing
    discussion = task.child_tasks.filter(
        status=Task.Status.PENDING, execution_reason__startswith=CARD_DISCUSSION_PREFIX
    ).first()
    if discussion is not None:
        absorbed = f"{discussion_context}{discussion.execution_reason}"
        still_pending = Task.objects.filter(
            pk=discussion.pk, status=Task.Status.PENDING, execution_reason=discussion.execution_reason
        )
        if still_pending.update(execution_reason=absorbed):
            discussion.execution_reason = absorbed
            return discussion
    refuse_unplanned_mint(task.ticket, phase=task.phase, task=task)
    return _continuation_child(task, reason=reason, fresh_reason=reason_with_question if question else reason)


def _continuation_child(task: Task, *, reason: str, fresh_reason: str = "") -> Task:
    """The task that carries on *task*, in its conversation when it can be continued, taking over its part."""
    refuse_unapproved_start(task.ticket, phase=task.phase, admin_message=task.ticket.is_standing_conversation())
    last = task.attempts.effective().order_by("-pk").first()
    agent_session_id = last.agent_session_id if last else ""
    session = Session.objects.create(ticket=task.ticket, agent_id=agent_session_id or "headless-resume")
    continuation = Task.SessionContinuation.PARENT
    if last is not None and last.cannot_continue_its_conversation():
        task.ticket.pop_task_thread(int(task.pk))
        continuation = Task.SessionContinuation.FRESH
        reason = fresh_reason or reason
    child = Task.objects.create(
        ticket=task.ticket,
        session=session,
        phase=task.phase,
        execution_reason=reason,
        parent_task=task,
        session_continuation=continuation,
    )
    TaskPart.objects.filter(task=task, integrated_at__isnull=True).update(task=child)
    return child


def schedule_card_discussion(task: Task, *, event_id: str, message: str) -> Task:
    """Queue a continuation to answer one owner message without treating it as a card decision."""
    marker = f"{CARD_DISCUSSION_PREFIX}{event_id}: "
    with transaction.atomic():
        existing = task.child_tasks.filter(execution_reason__contains=marker).first()
        if existing is not None:
            return existing
        pending = task.child_tasks.filter(
            status=Task.Status.PENDING, execution_reason__startswith=CARD_DISCUSSION_PREFIX
        ).first()
        if pending is not None:
            expanded = f"{pending.execution_reason}\n{marker}{message}"
            still_pending = Task.objects.filter(
                pk=pending.pk, status=Task.Status.PENDING, execution_reason=pending.execution_reason
            )
            if still_pending.update(execution_reason=expanded):
                pending.execution_reason = expanded
                return pending
        refuse_non_work_item_mint(task.ticket, phase=task.phase)
        refuse_unplanned_mint(task.ticket, phase=task.phase, task=task)
        return _continuation_child(task, reason=f"{marker}{message}")

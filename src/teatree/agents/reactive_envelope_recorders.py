"""Server-side persistence for the shell-denied reactive phases' typed envelopes.

The reactive phases (``scanning_news`` / ``triage_assessing`` / ``answering`` /
``escalation_composing``) run shell-denied: their headless agent cannot run the
``t3`` CLI, so it hands its work back through a typed result-envelope channel
and THIS module is the server-side half that persists the returned structure.
Split out of ``attempt_recorder`` (at its module-health LOC cap) —
``record_result_envelope`` calls :func:`record_reactive_envelopes` after the
evidence gate has already refused a summary-only run, so each channel field is
present and non-empty here.
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING, cast

from django.db import transaction
from django.utils import timezone

from teatree.agents.agent_verdict_sites import AgentVerdicts
from teatree.agents.coordinator_answer_contract import blocks_actions, fit_reply, repaired_reply, standing_rule_line
from teatree.agents.coordinator_peer_messenger import send_to_ticket_peer
from teatree.agents.owner_answer import AnswerThread, post_owner_answer
from teatree.agents.result_payloads import (
    answer_text,
    recommendation_issue_url,
    suggestion_url,
    triage_verdict,
    unowned_open_items,
)
from teatree.agents.result_schema import AgentResultBlob, AnswerEnvelope, ArticleSuggestion, TriageRecommendation
from teatree.core.answering.coordinator_actions import run_coordinator_actions
from teatree.core.answering.news_candidate_card import record_decision
from teatree.core.escalation.raise_card import CARD_OPTIONS, SituationKind
from teatree.core.intake.ticket_assessment import record_returned
from teatree.core.modelkit.gate_registry import RAISE_OPEN_ITEM, get_resolver
from teatree.core.modelkit.notify_policy import NotifyAudience
from teatree.core.modelkit.owner_decision import AdminDecision, owner_decision
from teatree.core.modelkit.phases import (
    ANSWERING_PHASES,
    ARCHITECTURAL_REVIEW_PHASE,
    SCANNING_NEWS_PHASE,
    TICKET_ASSESSING_PHASE,
    is_coordinating,
    normalize_phase,
)
from teatree.core.modelkit.question_card import CardOption, QuestionCard, internal_shorthand, word_limit_problem
from teatree.core.models import (
    DeferredQuestion,
    DeferredQuestionError,
    EscalationRequest,
    PendingArticleSuggestion,
    PendingTriageRecommendation,
    Task,
)
from teatree.core.models.owner_card_subject import ticket_subject
from teatree.core.models.thread_binding import AnswerFate
from teatree.core.models.ticket_number import derive_issue_number
from teatree.core.news_digest import DigestItem, digest_key, render_digest
from teatree.core.news_sources import read_sources
from teatree.core.notify import NotifyKind, notify_user
from teatree.core.owner_dm.architectural_review_notice import announce_completed, announce_held
from teatree.core.question_heal import record_withheld

if TYPE_CHECKING:
    from teatree.core.backend_protocols import CodeHostBackend

#: Shell-denied reactive phases whose headless agent hands its work back through
#: a typed envelope channel: the agent cannot run the ``t3`` CLI, so the
#: recorder is the server-side half that persists the returned structure. The
#: ``PHASE_REQUIRED_EVIDENCE`` gate has already refused a summary-only run before
#: these fire, so the channel field is present and non-empty here.
_TRIAGE_ASSESSING_PHASE = "triage_assessing"
_ANSWERING_PHASE = "answering"
_ESCALATION_COMPOSING_PHASE = "escalation_composing"

logger = logging.getLogger(__name__)

_DRAFT_QUESTION = "May I post this reply for you?"
_DRAFT_CARD = QuestionCard(
    decision=AdminDecision.PUBLIC_POST,
    checked=("A reply was drafted and it was not delivered in your own direct message thread.",),
    blocker="Only the owner can approve a post made in their name.",
    why="A drafted answer is waiting, and nothing is posted until you decide.",
    options=(
        CardOption("Post it", "I post the reply as written.", recommended=True),
        CardOption("Do not post", "I drop the reply."),
    ),
)


def record_reactive_envelopes(
    task: Task,
    result: AgentResultBlob,
    *,
    phase: str,
    schedule_answer: Callable[[], None] | None = None,
    schedule_digest: Callable[[list[PendingArticleSuggestion], int], None] | None = None,
) -> None:
    """Persist whichever reactive-phase envelope channel *task*'s phase owns.

    Each helper self-gates on the phase, so this dispatches to all three and the
    non-matching ones are no-ops — one call site in ``record_result_envelope``.

    The work item is filed BEFORE the answer is delivered so the reply the owner
    reads can name the issue that tracks their request — a promise and the
    admissible row backing it land together, or neither does.
    """
    _file_unowned_open_items(task, result)
    if (rows := _maybe_record_article_suggestions(task, result, phase=phase)) is not None:
        sources_read = len(read_sources(result.get("source_reads")))
        if schedule_digest is None:
            post_press_review_digest(task, rows, sources_read=sources_read)
        else:
            schedule_digest(rows, sources_read)
    _maybe_record_triage_recommendations(task, result, phase=phase)
    if schedule_answer is None:
        deliver_answer(task, result, phase=phase)
    elif normalize_phase(phase or task.phase) in ANSWERING_PHASES and (
        answer_text(result.get("answer")) or result.get("actions") or result.get("work_item")
    ):
        schedule_answer()
    _maybe_record_escalation_card(task, result, phase=phase)
    if normalize_phase(phase or task.phase) == TICKET_ASSESSING_PHASE:
        returned = result.get("ticket_assessment")
        assessed = returned if isinstance(returned, dict) else {}
        AgentVerdicts.ticket_start(task, assessed)
        record_returned(task, assessed)


def deliver_answer(
    task: Task, result: AgentResultBlob, *, phase: str, message: AnswerThread | None = None
) -> AnswerFate:
    """The one way an answer leaves a run, at a turn's end or as its final record: filed, acted on, checked, posted.

    *message* is where a mid-session turn's answer goes, in any channel (``NO_THREAD``: its actions run, nothing is
    posted); without it the answer goes to the task's own.
    """
    work_item = _maybe_file_work_item(task, result, phase=phase)
    notes = ([work_item.thread_note()] if work_item is not None else []) + _run_coordinator_actions(
        task, result, phase=phase
    )
    return _maybe_record_answer_draft(task, result, phase=phase, notes=notes, message=message)


def _file_unowned_open_items(task: Task, result: AgentResultBlob) -> None:
    items = unowned_open_items(result.get("open_items"))
    if not items:
        return
    try:
        raise_open_item = get_resolver(RAISE_OPEN_ITEM)
    except KeyError:
        logger.warning(
            "task %s: no obligation ledger is installed, so %s open item(s) stay unfiled", task.pk, len(items)
        )
        return
    for item in items:
        if row := str(raise_open_item(task, str(item.get("what") or "").strip() or "open item")):
            item["id"] = row


def announce_completed_architectural_review(task: Task, result: AgentResultBlob, *, phase: str) -> None:
    if normalize_phase(phase or task.phase) == ARCHITECTURAL_REVIEW_PHASE:
        if result.get("needs_user_input"):
            announce_held(task, "awaiting the owner's answer", hold_kind="owner_answer")
        else:
            announce_completed(task, str(result.get("summary") or ""))


def _maybe_record_article_suggestions(
    task: Task, result: AgentResultBlob, *, phase: str
) -> list[PendingArticleSuggestion] | None:
    """Settle each newly verified news candidate before delivering the digest; ``None`` outside a news scan."""
    if normalize_phase(phase or task.phase) != SCANNING_NEWS_PHASE:
        return None
    suggestions = result.get("article_suggestions")
    if not isinstance(suggestions, list):
        return []
    overlay = task.ticket.overlay
    recorded: list[PendingArticleSuggestion] = []
    for raw_item in suggestions:
        url = suggestion_url(raw_item)
        if not url:
            continue
        item = cast("ArticleSuggestion", raw_item)
        with transaction.atomic():
            row = PendingArticleSuggestion.record_candidate(
                url=url,
                title=str(item.get("title") or ""),
                summary=str(item.get("rationale") or ""),
                overlay=overlay,
            )
            if row is not None:
                record_decision(row, item)
                recorded.append(row)
    return recorded


def post_press_review_digest(task: Task, rows: "list[PendingArticleSuggestion]", *, sources_read: int) -> None:
    """Deliver this scan's press review to the dashboard, mirrored to a chat when one is set up, once per task.

    Record-and-proceed: a failed post is logged and swallowed after decisions persist.
    """
    text = render_digest(
        [
            DigestItem(
                title=row.title or row.url,
                url=row.url,
                rationale=row.summary,
                decision=row.get_status_display(),
                issue_url=row.issue_url,
            )
            for row in rows
        ],
        scanned_on=timezone.localdate().isoformat(),
        sources_read=sources_read,
    )
    if not text:
        return
    try:
        notify_user(
            text,
            kind=NotifyKind.INFO,
            idempotency_key=digest_key(task.pk),
            audience=NotifyAudience.ADMIN_DELIVERY,
            linkify=False,
        )
    except Exception:
        logger.warning("press-review digest post failed — candidates are recorded regardless", exc_info=True)


def _maybe_record_triage_recommendations(task: Task, result: AgentResultBlob, *, phase: str) -> None:
    """Persist a triage_assessing agent's returned ``triage_recommendations``.

    One ``PENDING`` :class:`PendingTriageRecommendation` per assessed issue, idempotent
    by issue URL (a re-assessment never duplicates) and fail-closed on an unknown
    verdict — the shell-denied assessor hands the batch back and the server persists
    it. The ``triage_cards`` scanner then settles what it can and asks the owner one card
    per remaining row; the mechanical triage applier acts on the answer. A
    non-triage_assessing phase or a result with no ``triage_recommendations`` list is
    a no-op.
    """
    if normalize_phase(phase or task.phase) != _TRIAGE_ASSESSING_PHASE:
        return
    recommendations = result.get("triage_recommendations")
    if not isinstance(recommendations, list):
        return
    overlay = task.ticket.overlay
    for raw_item in recommendations:
        issue_url = recommendation_issue_url(raw_item)
        if not issue_url:
            continue
        item = cast("TriageRecommendation", raw_item)
        raw_labels = item.get("suggested_labels")
        labels = [s for s in raw_labels if isinstance(s, str)] if isinstance(raw_labels, list) else []
        PendingTriageRecommendation.record_candidate(
            issue_url=issue_url,
            verdict=triage_verdict(item),
            title=str(item.get("title") or ""),
            suggested_labels=labels,
            priority=str(item.get("priority") or ""),
            duplicate_of=str(item.get("duplicate_of") or ""),
            rationale=str(item.get("rationale") or ""),
            overlay=overlay,
        )
    AgentVerdicts.backlog_triage(task.execution_reason, recommendations)


def _run_coordinator_actions(task: Task, result: AgentResultBlob, *, phase: str) -> list[str]:
    """Owner-visible outcomes of the answering agent's proposed actions."""
    if normalize_phase(phase or task.phase) not in ANSWERING_PHASES or blocks_actions(result.get("answer")):
        return []
    try:
        return run_coordinator_actions(task, result.get("actions"), messenger=send_to_ticket_peer)
    except Exception:
        logger.exception("Coordinator actions failed for task %s; the reply is still delivered", task.pk)
        return []


def _maybe_file_work_item(task: Task, result: AgentResultBlob, *, phase: str) -> "WorkItemOutcome | None":
    """File what the answering agent said the request becomes; ``None`` when it said nothing.

    A filing that cannot happen — no code host, no declared repo, a body the leak gate
    refused — degrades to a STATED reason carried into the thread, never a swallowed
    failure: the draft already exists, and telling the owner "I could not file this,
    here is why" beats posting a reply that silently promises nothing.
    """
    from teatree.core.answering.work_item_filing import WorkItemFilingError, file_work_item, filing_repo

    if normalize_phase(phase or task.phase) != _ANSWERING_PHASE:
        return None
    envelope = result.get("work_item")
    if not isinstance(envelope, dict) or not envelope:
        return None
    overlay = task.ticket.overlay
    try:
        host = _resolved_code_host(overlay)
        filed = file_work_item(task, dict(envelope), host=host, repo_for=partial(filing_repo, overlay))
    except WorkItemFilingError as exc:
        logger.warning("Work-item filing failed for task %s: %s", task.pk, exc)
        return WorkItemOutcome(url="", failure=str(exc))
    if filed is None:
        return None
    if filed.withheld:
        return WorkItemOutcome(url="", failure=filed.withheld_reason)
    return WorkItemOutcome(url=filed.url)


def _resolved_code_host(overlay: str) -> "CodeHostBackend":
    """*overlay*'s code host as a filing step: it raises where the caller states the failure.

    Resolution runs an overlay-supplied provider, so it fails as many ways as filing
    does — and an escape here reaches the recorder before the reply is delivered, so
    the owner gets neither an issue nor an answer.
    """
    from teatree.core.answering.work_item_filing import CodeHostUnresolvableError, NoCodeHostError
    from teatree.core.backend_factory import code_host_from_overlay

    try:
        host = code_host_from_overlay(overlay or None)
    except Exception as exc:  # every provider fails differently, and any escape takes the reply with it
        raise CodeHostUnresolvableError(overlay, exc) from exc
    if host is None:
        raise NoCodeHostError(overlay)
    return host


@dataclass(frozen=True, slots=True)
class WorkItemOutcome:
    """Where an answering run's work item landed, or why it did not."""

    url: str
    failure: str = ""

    def thread_note(self) -> str:
        """The line appended to the owner's reply — a clickable ref, or the stated failure."""
        if self.failure:
            return f"Could not file a tracking issue for this: {self.failure}"
        number = derive_issue_number(self.url)
        label = f"#{number}" if number else "the tracking issue"
        return f"Tracking as <{self.url}|{label}>."


def _maybe_record_answer_draft(
    task: Task,
    result: AgentResultBlob,
    *,
    phase: str,
    notes: list[str] | None = None,
    message: AnswerThread | None = None,
) -> AnswerFate:
    """Deliver an answering agent's returned ``answer`` draft; how it left.

    A reply to the OWNER's own inbound DM (an answering task the reactive
    Slack-answer cycle delegated, carrying its ``slack_answer`` context on the
    ticket) is SENT immediately, threaded under the owner's message — answering
    the owner is never a post *on the owner's behalf*, so it must never route
    through the away/approval defer gate that parks the box's self-initiated
    questions.

    Any other answering task (a colleague/channel thread the agent answers on
    the user's behalf) still hands the draft back through a
    :class:`DeferredQuestion` (correlated via ``parked_task``) for approval —
    that on-behalf gate is unchanged. A non-answering phase or a result with no
    ``answer`` text is a no-op.
    """
    raw_answer = result.get("answer")
    answer = answer_text(raw_answer)
    if normalize_phase(phase or task.phase) not in ANSWERING_PHASES or not answer:
        return AnswerFate.NO_ANSWER
    if message is not None and not message.channel:
        return AnswerFate.NO_THREAD
    text = fit_reply(answer, task, phase, tail=[*(notes or []), standing_rule_line(task, raw_answer, phase)])
    if is_coordinating(phase or task.phase):
        text = repaired_reply(text, channel=AnswerThread.channel_of(task, message))
    if post_owner_answer(task, text, message, answer=answer):
        return AnswerFate.POSTED
    if is_coordinating(phase or task.phase) and message is None and not task.slack_answer_context().get("channel"):
        logger.info("Coordinator task %s answered no Slack message, so nothing is posted or carded", task.pk)
        return AnswerFate.NO_THREAD
    envelope = cast("AnswerEnvelope", raw_answer)
    thread_ref = str(envelope.get("thread_ref") or "").strip()
    where = f" (thread {thread_ref})" if thread_ref else ""
    if problems := [*_DRAFT_CARD.quote_problems(_DRAFT_QUESTION, text), *_draft_text_problems(text)]:
        record_withheld(
            f"Approve this drafted reply{where}?\n\n{text}",
            problems,
            parked_task=task,
            task_session=task.session,
            dedupe_marker=f"answer-draft:{task.pk}",
        )
        return AnswerFate.CARDED
    DeferredQuestion.record(_DRAFT_QUESTION, parked_task=task, card=_DRAFT_CARD.with_quote(_DRAFT_QUESTION, text))
    return AnswerFate.CARDED


def _draft_text_problems(text: str) -> list[str]:
    """What keeps a reply draft off a card: a quote is shown as written, so the draft's own words are checked here."""
    shorthand = internal_shorthand(text)
    too_long = word_limit_problem(text)
    return [
        *([f"the draft uses internal shorthand: {', '.join(shorthand)}"] if shorthand else []),
        *filter(None, [too_long]),
    ]


def _maybe_record_escalation_card(task: Task, result: AgentResultBlob, *, phase: str) -> None:
    """Turn an escalation-composer's returned text into the real owner card.

    The decision, checked facts, blocker, subject and options are the bound
    ``EscalationRequest``'s FIXED facts — only ``question``/``why`` come from
    the model. A rejection (``DeferredQuestionError``, e.g. internal
    shorthand) bumps the request's own retry counter rather than ever
    falling back to a hardcoded template; the next ``raise_card`` call
    after the retry window retries with a fresh composition attempt. An empty ``question``
    counts as a rejected attempt the same way. A non-matching phase or a
    missing/already-settled request is a no-op — the obligation stays owed either way.
    """
    if normalize_phase(phase or task.phase) != _ESCALATION_COMPOSING_PHASE:
        return
    raw_card = result.get("escalation_card")
    card_envelope = raw_card if isinstance(raw_card, dict) else {}
    question = str(card_envelope.get("question") or "").strip()
    request = EscalationRequest.objects.filter(task=task, status=EscalationRequest.Status.PENDING).first()
    if request is None:
        return
    if not question:
        request.record_rejected_composition(error="the composer returned no question")
        return
    decision = owner_decision(request.decision)
    situation_kind = next((kind for kind in SituationKind if kind.value == request.situation_kind), None)
    if decision is None or situation_kind is None:
        request.record_rejected_composition(error="the stored decision or situation is not one this build knows")
        return
    facts = request.facts if isinstance(request.facts, dict) else {}
    why = str(card_envelope.get("why") or "").strip()
    card = QuestionCard(
        decision=decision,
        checked=tuple(str(fact) for fact in facts.get("checked") or ()),
        blocker=str(facts.get("blocker") or ""),
        why=why,
        options=CARD_OPTIONS.get(situation_kind, ()),
        subject=str(facts.get("subject") or ""),
        about=ticket_subject(request.ticket) if request.ticket is not None else None,
    )
    context = request.private_context if isinstance(request.private_context, dict) else {}
    card = card.with_quote(question, str(context.get("quoted_text") or ""))
    try:
        DeferredQuestion.record(question, dedupe_marker=request.dedupe_marker, card=card, composed=True)
    except DeferredQuestionError as exc:
        request.record_rejected_composition(error=str(exc))
        return
    request.mark_recorded()

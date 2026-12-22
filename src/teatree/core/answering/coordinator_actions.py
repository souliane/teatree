"""Run the coordinator's proposed actions: the closed table, then the owner's four limits, then one write.

The answering phase reads untrusted thread text and holds no write tool, so it can only RETURN an
``actions`` list. Each entry runs here, in order, only when its kind is in the table, it declares
no argument beyond the kind's own, and the evidence the owner's own message carries still holds.
A refusal runs nothing and is recorded with its reason; the owner sees each confirmed receipt or
refusal, never a model claim that an action happened.

A coordinating task's list runs the whole table when its own recorded asker is an admin; ``cancel_task`` also takes a
task its conversation's runs created. A colleague's run proposes only ``request_work``, which becomes one card in the
admin channel and starts nothing.
"""

import contextlib
import hashlib
import json
import logging
import re
import unicodedata
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Protocol, TypedDict

from django.db import transaction

from teatree.agents.data_fence import data_rule, fenced
from teatree.core.answering.escalation import answerable_request, close_answered_request
from teatree.core.answering.question_coordinator import coordinate_answer, matching_owner_basis
from teatree.core.asking.ladder import ask
from teatree.core.managers_issue_match import reference_issue_q
from teatree.core.modelkit.card_subject import CardSubject, SubjectKind
from teatree.core.modelkit.coordinator_action import (
    MESSAGE_PEER_MAX_CHARS,
    REQUEST_WORK,
    CoordinatorActionKind,
    action_refusal,
    card_refusal,
)
from teatree.core.modelkit.dispatch_origin import dispatch_origin_tag
from teatree.core.modelkit.gate_registry import ASKED_BY_COLLEAGUE, get_resolver
from teatree.core.modelkit.owner_decision import ADMIN_KEPT_DECISIONS, AdminDecision, owner_decision
from teatree.core.modelkit.phases import COORDINATING_PHASE, is_coordinating
from teatree.core.modelkit.question_card import QuestionCard
from teatree.core.models import DeferredQuestion, Directive, OutboundClaim, Task, ThreadBinding, Ticket
from teatree.core.models.asker import asker_is_admin
from teatree.core.models.deferred_question import DeferredQuestionError
from teatree.core.models.task_cancel_source import record_cancel
from teatree.core.models.task_enqueue import enqueue_phase_task
from teatree.core.notify_ledger import coordinator_reply_key
from teatree.core.on_behalf_egress import OnBehalfPostBlockedError
from teatree.core.publishing.own_message_egress import OwnMessageEgress, OwnMessageRefusedError, OwnMessageRequest
from teatree.core.send_proxy import SendBlockedError
from teatree.types import AdminCardKind
from teatree.url_classify import find_forge_refs
from teatree.utils.env import RUN_TASK_ENV, scoped_environ
from teatree.utils.url_slug import is_slack_conversation_anchor

if TYPE_CHECKING:
    from teatree.core.backend_protocols import MessagingBackend

logger = logging.getLogger(__name__)

AUDIT_KEY = "coordinator_actions"
WORK_REQUEST_PASSED = "I passed your request to the admins; nothing starts until one of them says so."
WORK_REQUEST_MARKER = f"{AdminCardKind.PRODUCT_SCOPE}colleague-request:"

_SLACK_TS = re.compile(r"[0-9]{1,18}\.[0-9]{1,9}")
_CARD_MENTION = re.compile(r"(?i)(?:\b(?:card|question)s?\s*#?|#)([0-9]{1,18})")
# Slack escapes a typed ">" as "&gt;"; a ">>>" opener quotes every later line of the coalesced message unit.
# Matched only against _marker_candidate()'s normalized form, so no leading-whitespace class is needed here.
_BLOCKQUOTE_MARKER = r"(?:>|&gt;)"
_BLOCKQUOTE_LINE = re.compile(rf"^{_BLOCKQUOTE_MARKER}")
_MULTI_PARAGRAPH_QUOTE_LINE = re.compile(rf"^{_BLOCKQUOTE_MARKER}{{3,}}")


# Every general-category group whose members render no glyph of their own at the start of a
# line: Cc/Cf/Cs (control, format, surrogate) and Mn/Mc/Me (marks, which combine onto a
# preceding glyph and have nothing to combine onto here) — a positive "renders nothing visible"
# definition rather than a per-bypass codepoint list, so the next combining/invisible category
# someone tries does not need its own round.
_NON_VISIBLE_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Mn", "Mc", "Me"})


def _without_non_visible(text: str) -> str:
    return "".join(c for c in text if unicodedata.category(c) not in _NON_VISIBLE_CATEGORIES)


def _marker_candidate(line: str) -> str:
    """*line*, normalized for quote-marker detection only (the text kept as the owner's own words is untouched).

    Non-visible characters go BEFORE NFKC, which would otherwise compose a marker with a following
    combining mark into a different character (``>`` + U+0338 is ``≯``), and AFTER it, because NFKC
    can itself produce one. NFKC folds a confusable marker (e.g. U+FF1E FULLWIDTH GREATER-THAN SIGN)
    to its ASCII form; left-stripping the result closes the leading-Unicode-space bypass.
    """
    return _without_non_visible(unicodedata.normalize("NFKC", _without_non_visible(line))).lstrip()


class ActionRefusedError(Exception):
    """The action is well-formed but its evidence does not hold; nothing was written."""


@dataclass(frozen=True, slots=True)
class ActionOutcome:
    executed: bool
    detail: str


@dataclass(frozen=True, slots=True)
class PeerReceipt:
    """The mailbox's answer: ``accepted`` only when the peer took the message, else *detail* says why not."""

    accepted: bool
    detail: str


class PeerMessenger(Protocol):
    """Sends *text* to the one live agent on *ticket*; core holds no mailbox, so the caller supplies this."""

    def __call__(self, ticket: Ticket, text: str, key: str) -> PeerReceipt: ...


class ActionAudit(TypedDict, total=False):
    queued_task: int


@dataclass(frozen=True, slots=True)
class ActionContext:
    task: Task
    key: str
    messenger: PeerMessenger | None
    audit: ActionAudit = field(default_factory=ActionAudit)


def owner_message(task: Task) -> str:
    """The owner's own typed words — a quoted/forwarded block names nothing the owner can act on.

    Split on a real newline first so a quote that itself spans a non-newline Unicode line break
    (U+2028 etc.) stays one unit; within that unit, a quote marker on any visual sub-line still
    drops everything from there to the unit's end, so a sub-line boundary cannot smuggle a marker
    past the start-of-string check either way.
    """
    return unquoted_words(str(task.slack_answer_context().get("question") or ""))


def unquoted_words(raw: str) -> str:
    kept_chunks: list[str] = []
    for chunk in raw.split("\n"):
        kept, opens_multi_paragraph_quote = _unquoted_lines(chunk)
        kept_chunks.append(kept)
        if opens_multi_paragraph_quote:
            break
    return "\n".join(kept_chunks)


def _unquoted_lines(chunk: str) -> tuple[str, bool]:
    """The lines of *chunk* before its first quote marker, and whether any line of it opens a ``>>>`` quote.

    A single-quote marker ends the kept lines but not the scan, so a ``>>>`` opener on a later visual
    sub-line of the same unit still reports its multi-paragraph reach.
    """
    kept: list[str] = []
    quoted = False
    for sub in chunk.splitlines() or [chunk]:
        candidate = _marker_candidate(sub)
        if _MULTI_PARAGRAPH_QUOTE_LINE.match(candidate):
            return "\n".join(kept), True
        quoted = quoted or _BLOCKQUOTE_LINE.match(candidate) is not None
        if not quoted:
            kept.append(sub)
    return "\n".join(kept), False


def _tracked_ticket(conversation: Ticket, named: str) -> Ticket:
    target = Ticket.objects.in_flight(conversation.overlay).filter(reference_issue_q(named)).order_by("-pk").first()
    if target is None or not target.is_admissible():
        message = "no open tracked ticket matches it"
        raise ActionRefusedError(message)
    return target


def _named_ticket(task: Task, named: str) -> Ticket:
    recorded = str(task.slack_answer_context().get("work_issue_url") or "")
    if named != recorded and named not in find_forge_refs(owner_message(task)):
        message = "the conversation does not identify that work ticket"
        raise ActionRefusedError(message)
    return _tracked_ticket(task.ticket, named)


def _bind_thread(context: ActionContext, arguments: Mapping[str, object]) -> str:
    conversation = context.task.ticket
    if not is_slack_conversation_anchor(conversation.issue_url):
        message = "the task's ticket is not a Slack conversation"
        raise ActionRefusedError(message)
    named = str(arguments.get("ticket") or "")
    if named not in find_forge_refs(owner_message(context.task)):
        message = "the owner's message does not name that ticket"
        raise ActionRefusedError(message)
    target = _tracked_ticket(conversation, named)
    with transaction.atomic():
        bindings = ThreadBinding.of_task(context.task).select_for_update()
        if not bindings.exists():
            message = "this thread is not bound"
            raise ActionRefusedError(message)
        bindings.update(ticket=target)
    return f"Bound this thread to <{target.issue_url}|#{target.ticket_number}>."


def _queue_task(context: ActionContext, arguments: Mapping[str, object]) -> str:
    conversation = context.task.ticket
    if not conversation.is_conversation():
        message = "the task's ticket is not a conversation"
        raise ActionRefusedError(message)
    named = arguments.get("ticket")
    if not isinstance(named, str) or not named:
        message = "queue_task needs a ticket URL"
        raise ActionRefusedError(message)
    target = conversation if named == conversation.issue_url else _named_ticket(context.task, named)
    with transaction.atomic():
        target = Ticket.objects.select_for_update().get(pk=target.pk)
        if target.state not in Ticket.EARLY_STATES:
            message = f"planning is not available from {target.state}"
            raise ActionRefusedError(message)
        if not Task.loop_dispatched(role=target.role, phase="planning"):
            message = f"no sub-agent plans a {target.role} ticket"
            raise ActionRefusedError(message)
        in_flight = Task.objects.in_flight_for_phase(target.overlay, "planning").filter(ticket=target)
        standing = target.is_standing_conversation()
        if standing:
            origin = context.task.slack_answer_context()
            in_flight = in_flight.filter(
                slack_origin__channel=origin.get("channel"), slack_origin__slack_ts=origin.get("slack_ts")
            )
        queued = in_flight.order_by("pk").first()
        if queued is None:
            queued = enqueue_phase_task(
                ticket=target,
                phase="planning",
                reason=_planning_reason(context.task) if standing else "Plan this ticket from its recorded context.",
                agent_id="coordinator",
            )
            if standing:
                queued.merge_slack_origin(**context.task.slack_origin)
            context.audit["queued_task"] = queued.pk
    return f"Planning is queued as TODO-{queued.pk}."


def _planning_reason(task: Task) -> str:
    """The standing row records no request of its own, so the plan is asked of the message itself."""
    question = str(task.slack_answer_context().get("question") or "")
    return f"Plan the request in this message.\n{fenced('OWNER MESSAGE', question)}\n{data_rule('OWNER MESSAGE')}"


def _settle_card(context: ActionContext, arguments: Mapping[str, object]) -> str:
    card = arguments.get("card")
    if not isinstance(card, str) or not re.fullmatch(r"[0-9]{1,18}", card):
        message = "settle_card needs a card number"
        raise ActionRefusedError(message)
    if int(card) not in {int(named) for named in _CARD_MENTION.findall(owner_message(context.task))}:
        message = "the owner's message does not name that card"
        raise ActionRefusedError(message)
    row = DeferredQuestion.owner_pending().filter(pk=int(card)).first()
    if row is None:
        message = "no pending owner card has that number"
        raise ActionRefusedError(message)
    question_card = QuestionCard.from_row(row.evidence, row.options_json) if isinstance(row.evidence, dict) else None
    if refusal := card_refusal(question_card.decision if question_card is not None else None):
        raise ActionRefusedError(refusal)
    basis = matching_owner_basis(row)
    if basis is None:
        message = "no recorded owner answer matches that card"
        raise ActionRefusedError(message)
    settled = coordinate_answer(row, basis, basis.answer_text)
    if settled is None:
        message = "that card cannot be settled from the owner's earlier answer"
        raise ActionRefusedError(message)
    return f"Settled card {settled.pk} with your earlier answer: {settled.answer_text}"


def _reply_target(asker_ticket: Ticket, named: str) -> Ticket:
    if named != asker_ticket.issue_url:
        message = "an open request lets the reply go to that ticket only"
        raise ActionRefusedError(message)
    return asker_ticket


def _refuse_owner_kept(request: DeferredQuestion | None) -> None:
    if request is not None and owner_decision(request.evidence["escalation"]["kind"]) in ADMIN_KEPT_DECISIONS:
        message = (
            "a request about a decision only the owner can make stays open for the owner "
            "unless a recorded owner grant covers it (the owner's reply on Slack records one)"
        )
        raise ActionRefusedError(message)


def _peer_message(arguments: Mapping[str, object]) -> tuple[str, str]:
    named, text = arguments.get("ticket"), arguments.get("text")
    if not isinstance(named, str) or not named:
        message = "message_peer needs a ticket URL"
        raise ActionRefusedError(message)
    if not isinstance(text, str) or not text.strip():
        message = "message_peer needs a message"
        raise ActionRefusedError(message)
    if len(text) > MESSAGE_PEER_MAX_CHARS:
        message = f"message_peer text is over {MESSAGE_PEER_MAX_CHARS} characters"
        raise ActionRefusedError(message)
    return named, text


def _conversation_target(context: ActionContext, named: str) -> tuple[Ticket, DeferredQuestion | None]:
    with contextlib.suppress(ActionRefusedError):
        target = _tracked_ticket(context.task.ticket, named)
        if (request := answerable_request(target.pk)) is not None:
            return target, request
    return _named_ticket(context.task, named), None


def _message_peer(context: ActionContext, arguments: Mapping[str, object]) -> str:
    ticket = context.task.ticket
    on_conversation = ticket.is_conversation()
    request = None if on_conversation else answerable_request(ticket.pk)
    if request is None and not on_conversation:
        message = "the task's ticket is not a conversation"
        raise ActionRefusedError(message)
    _refuse_owner_kept(request)
    named, text = _peer_message(arguments)
    if on_conversation:
        target, request = _conversation_target(context, named)
        _refuse_owner_kept(request)
    else:
        target = _reply_target(ticket, named)
    if context.messenger is None:
        message = "no live mailbox is connected in this process"
        raise ActionRefusedError(message)
    receipt = context.messenger(target, text, context.key)
    if not receipt.accepted:
        raise ActionRefusedError(receipt.detail)
    link = f"<{target.issue_url}|#{target.ticket_number}>"
    if request is None:
        return f"Sent your message to the agent working on {link}."
    close_answered_request(request)
    return f"Answered the open request from the agent working on {link}."


def _unbind_thread(context: ActionContext, _arguments: Mapping[str, object]) -> str:
    conversation = context.task.ticket
    if not is_slack_conversation_anchor(conversation.issue_url):
        message = "the task's ticket is not a Slack conversation"
        raise ActionRefusedError(message)
    origin = context.task.slack_answer_context()
    with transaction.atomic():
        bindings = ThreadBinding.objects.select_for_update().filter(
            overlay=conversation.overlay,
            channel=str(origin.get("channel") or ""),
            thread_ts=str(origin.get("slack_ts") or ""),
        )
        bound = bindings.exclude(ticket=conversation).select_related("ticket").first()
        if bound is None:
            message = "this thread is not bound to a ticket"
            raise ActionRefusedError(message)
        previous = bound.ticket
        bindings.exclude(ticket=conversation).update(ticket=conversation)
    return f"Moved this thread back from <{previous.issue_url}|#{previous.ticket_number}> onto this conversation."


def _queued_by(conversation: Ticket) -> set[int]:
    return {
        int(entry["queued_task"])
        for entry in _audit(conversation).values()
        if isinstance(entry, dict) and entry.get("kind") == CoordinatorActionKind.QUEUE_TASK and entry.get("executed")
        if str(entry.get("queued_task") or "").isdecimal()
    }


def _queued_here(conversation: Ticket, task_pk: int) -> bool:
    """Queued by a ``queue_task`` here, or created by a coordinating run of this conversation (its dispatch tag)."""
    if task_pk in _queued_by(conversation):
        return True
    reason = Task.objects.filter(pk=task_pk).values_list("execution_reason", flat=True).first() or ""
    runs = Task.objects.filter(ticket=conversation, phase=COORDINATING_PHASE).values_list("pk", flat=True)
    return any(reason.startswith(dispatch_origin_tag(run)) for run in runs)


def _cancel_task(context: ActionContext, arguments: Mapping[str, object]) -> str:
    named = arguments.get("task")
    if not isinstance(named, str) or not re.fullmatch(r"[0-9]{1,18}", named):
        message = "cancel_task needs a task number"
        raise ActionRefusedError(message)
    if not _queued_here(context.task.ticket, int(named)):
        message = "that task was not queued by this coordinator"
        raise ActionRefusedError(message)
    with transaction.atomic():
        target = Task.objects.select_for_update().filter(pk=int(named), status=Task.Status.PENDING).first()
        if target is None:
            message = "that task is no longer pending"
            raise ActionRefusedError(message)
        record_cancel(target, "the coordinator withdrew the task it queued", source="coordinator")
    return f"Cancelled TODO-{target.pk}."


def _retract_reply(context: ActionContext, arguments: Mapping[str, object]) -> str:
    reply = arguments.get("reply")
    if not isinstance(reply, str) or not _SLACK_TS.fullmatch(reply):
        message = "retract_reply needs the timestamp of one of your replies"
        raise ActionRefusedError(message)
    channel = str(context.task.slack_answer_context().get("channel") or "")
    claim = OutboundClaim.objects.filter(idempotency_key=coordinator_reply_key(channel, reply)).first()
    if claim is None:
        message = "no reply of this coordinator has that timestamp here"
        raise ActionRefusedError(message)
    backend = _messaging(context.task)
    if backend is None:
        message = "no messaging backend is connected"
        raise ActionRefusedError(message)
    request = OwnMessageRequest(channel, reply, channel, "coordinator_retract_reply")
    try:
        with scoped_environ({RUN_TASK_ENV: str(context.task.pk)}):
            change = OwnMessageEgress(backend).change_own(request)
    except (OwnMessageRefusedError, OnBehalfPostBlockedError, SendBlockedError) as refused:
        raise ActionRefusedError(str(refused)) from refused
    response = {"ok": True} if change is None else change.response
    if response.get("ok") is not True and response.get("error") != "message_not_found":
        message = f"Slack did not confirm the delete ({response.get('error') or 'no error given'})"
        raise ActionRefusedError(message)
    claim.delete()
    return f"Removed my reply {reply} from this conversation."


def drop_captured_rule(captured_by: list[int], number: int | None = None) -> Directive:
    """Reject the rule a turn in *captured_by* captured (number *number*, else the latest) before the always answer."""
    with transaction.atomic():
        rules = Directive.objects.select_for_update().filter(extra__coordinator_task__in=captured_by)
        rule = (rules.filter(pk=number) if number is not None else rules.order_by("-pk")).first()
        if rule is None:
            message = "this conversation captured no rule with that number"
            raise ActionRefusedError(message)
        if rule.state not in Directive.AWAITING_ADMISSION_STATES:
            message = "that rule is no longer waiting for the admin's yes"
            raise ActionRefusedError(message)
        rule.reject("the admin said it was not a standing rule")
    return rule


def _drop_pending_rule(context: ActionContext, arguments: Mapping[str, object]) -> str:
    named = arguments.get("rule")
    if not isinstance(named, str) or not re.fullmatch(r"[0-9]{1,18}", named):
        message = "drop_pending_rule needs a rule number"
        raise ActionRefusedError(message)
    captured_here = list(Task.objects.filter(ticket=context.task.ticket).values_list("pk", flat=True))
    rule = drop_captured_rule(captured_here, int(named))
    return f"Dropped rule {rule.pk}; it was never admitted."


_PROCESSORS: Mapping[CoordinatorActionKind, Callable[[ActionContext, Mapping[str, object]], str]] = {
    CoordinatorActionKind.BIND_THREAD: _bind_thread,
    CoordinatorActionKind.QUEUE_TASK: _queue_task,
    CoordinatorActionKind.SETTLE_CARD: _settle_card,
    CoordinatorActionKind.MESSAGE_PEER: _message_peer,
    CoordinatorActionKind.UNBIND_THREAD: _unbind_thread,
    CoordinatorActionKind.CANCEL_TASK: _cancel_task,
    CoordinatorActionKind.RETRACT_REPLY: _retract_reply,
    CoordinatorActionKind.DROP_PENDING_RULE: _drop_pending_rule,
}


def _asked_by_a_colleague(task: Task) -> bool:
    return is_coordinating(task.phase) and bool(get_resolver(ASKED_BY_COLLEAGUE)(task.slack_answer_context()))


def _colleague_requests(task: Task, requests: list[object]) -> list[str]:
    return [
        _request_work(task, " ".join(str(request.get("text") or "").split()))
        for request in requests
        if isinstance(request, dict) and request.get("kind") == REQUEST_WORK
    ]


def _request_work(task: Task, text: str) -> str:
    if not text:
        return "Could not pass your request on: it says nothing to pass on."
    origin = task.slack_answer_context()
    channel, ts = str(origin.get("channel") or ""), str(origin.get("slack_ts") or "")
    permalink = _permalink(task, channel, ts)
    card = QuestionCard(
        decision=AdminDecision.PRODUCT_SCOPE,
        checked=("A colleague asked the factory for this work in Slack, and nothing has started.",),
        blocker="Work for a colleague starts only when an admin says so.",
        why="The admins have not planned this work yet.",
        quoted=text,
        about=CardSubject(SubjectKind.FACTORY, "A colleague's request in Slack", permalink),
    )
    try:
        ask(
            "Should the factory take on this work a colleague asked for?",
            card=card,
            marker=f"{WORK_REQUEST_MARKER}{channel}:{ts}:{hashlib.sha256(text.encode()).hexdigest()[:12]}",
        )
    except DeferredQuestionError as refused:
        logger.warning("The colleague's request card was refused: %s", refused)
        return f"Could not pass your request on to the admins: {refused}."
    return WORK_REQUEST_PASSED


def _permalink(task: Task, channel: str, ts: str) -> str:
    backend = _messaging(task)
    try:
        return backend.get_permalink(channel=channel, ts=ts) if backend is not None else ""
    except Exception:  # noqa: BLE001 — the link decorates the card; the card is raised without it
        logger.warning("No permalink for the colleague's message %s/%s", channel, ts)
        return ""


def _messaging(task: Task) -> "MessagingBackend | None":
    from teatree.core.backend_factory import messaging_from_overlay

    return messaging_from_overlay(task.ticket.overlay or None)


def _asked_by_someone_else_than_an_admin(task: Task) -> bool:
    return is_coordinating(task.phase) and not asker_is_admin(task.slack_answer_context())


def _key(task: Task, kind: str, arguments: Mapping[str, object]) -> str:
    identity = json.dumps([task.pk, kind, sorted(arguments.items())], default=str)
    return hashlib.sha256(identity.encode()).hexdigest()[:24]


def _run_one(task: Task, request: object, messenger: PeerMessenger | None) -> ActionOutcome | None:
    if not isinstance(request, dict):
        return ActionOutcome(executed=False, detail="an action must be an object")
    kind = str(request.get("kind") or "")
    arguments = {name: value for name, value in request.items() if name != "kind"}
    key = _key(task, kind, arguments)
    if key in _audit(task.ticket):
        return None
    context = ActionContext(task=task, key=key, messenger=messenger)
    if refusal := action_refusal(kind, arguments):
        outcome = ActionOutcome(executed=False, detail=refusal)
    else:
        try:
            outcome = ActionOutcome(executed=True, detail=_PROCESSORS[CoordinatorActionKind(kind)](context, arguments))
        except ActionRefusedError as exc:
            outcome = ActionOutcome(executed=False, detail=str(exc))
    entry = {"kind": kind, "executed": outcome.executed, "detail": outcome.detail, **context.audit}
    task.ticket.merge_extra(merge_into_dicts={AUDIT_KEY: {key: entry}})
    if not outcome.executed:
        logger.warning("Coordinator action %s refused for task %s: %s", kind or "(none)", task.pk, outcome.detail)
    return outcome


def _audit(ticket: Ticket) -> Mapping[str, object]:
    ticket.refresh_from_db(fields=["extra"])
    extra = ticket.extra if isinstance(ticket.extra, dict) else {}
    audit = extra.get(AUDIT_KEY)
    return audit if isinstance(audit, dict) else {}


def run_coordinator_actions(task: Task, requests: object, *, messenger: PeerMessenger | None = None) -> list[str]:
    """Owner-visible outcomes for each proposal, including refusals and partial failure."""
    if not isinstance(requests, list):
        return []
    if _asked_by_a_colleague(task):
        return _colleague_requests(task, requests)
    if _asked_by_someone_else_than_an_admin(task):
        return []
    receipts: list[str] = []
    for request in requests:
        try:
            outcome = _run_one(task, request, messenger)
        except Exception:
            logger.exception("Coordinator action failed for task %s", task.pk)
            kind = str(request.get("kind") or "action") if isinstance(request, dict) else "action"
            receipts.append(f"Could not confirm {kind}.")
            continue
        if outcome is None:
            continue
        if outcome.executed:
            receipts.append(outcome.detail)
        else:
            kind = str(request.get("kind") or "action") if isinstance(request, dict) else "action"
            receipts.append(f"Could not run {kind}: {outcome.detail}.")
    return receipts

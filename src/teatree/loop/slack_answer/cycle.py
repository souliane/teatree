"""One reactive Slack-answer cycle.

Where ``SlackDmRecorder`` only records user DMs, this cycle *answers* them
out-of-band — event-driven off the inbound-event wake (~1s), with a 5m fallback
timer — so a quick ack / status question gets a reply in seconds, not at the next
slower per-loop tick, and at near-zero token cost.

This cycle stamps ``loop_replied_at`` (loop reply posted) and
deliberately does NOT touch ``answered_at`` — the strict "the agent personally
replied" record, so a token-cheap loop reply never reads as one. The columns are
orthogonal single-use CAS transitions, so a row can be loop-replied and
agent-answered independently with no race and no double reply.

Per unit, oldest-first, bounded to :data:`_BATCH` per cycle. First a
no-LLM :eyes: receipt reaction, exactly once (``mark_eyes_reacted`` CAS)
even across cycle re-runs. The question binder sees a recorded card answer
first; a ticket status request then uses ticket rows without a model turn.
Other bound replies reach the ticket's live session before ordinary routing. A message
that reaches the coordinator goes to its coordinating session, and no reading decides
that route. Only a message that reaches no coordinator and binds to nothing is READ
(the cycle's ``reader``, :func:`~teatree.loop.inbound_reading.default_reader` unless a
caller passes one: one cheap model turn, keyword fallback) and routed on what it means,
not on which keywords it contains:

- **nothing to do** (an FYI, a bare thanks) → react 🙏 NOTED,
    ``mark_loop_replied("ack")``, NO thread post.
- **an answerable question** → :func:`build_simple_answer`; post the
    threaded reply, read-back-verify, only THEN ``mark_loop_replied("simple")``
    and react ✅ DONE. A post or read-back failure leaves the row
    loop-unreplied for retry and stamps nothing.
- **anything implying work** — an instruction, a correction, or a question
    that needs investigation — is ORCHESTRATED: the request is deduplicated
    against the control plane's live lanes
    (:func:`~teatree.loop.slack_answer.orchestration.find_coverage`) and
    either ONE PENDING task is dispatched (the loop's ``claim-next`` spawns
    the bounded sub-agent — no new spawn path) or the covering lane is
    reported in-thread. Either way the unit is reacted 🔧 IN FLIGHT.

Two rules govern what the owner sees, because Slack is the only surface they
read. **The reaction vocabulary is disjoint** — receipt, in-flight, noted
and done are four different emojis, so "seen" can never be mistaken for
"handled" (:mod:`~teatree.loop.slack_answer.vocabulary`). And **✅ is placed
only behind a verified delivery**: dispatching work is not completing it.
A fresh dispatch posts no prose (the reaction carries it), while a
request that is already covered DOES post, because "task 42 has this" is
information the owner does not otherwise have and is what stops them waiting.

Per-unit ``try/except`` keeps one bad unit from blocking the rest.
"""

import datetime as dt
import logging
from collections.abc import Callable

from django.db.models import Exists, OuterRef, Subquery
from django.utils import timezone

from teatree.agents.withheld_answer import open_withheld_answers
from teatree.core.backend_protocols import MessagingBackend
from teatree.core.models import PendingChatInjection, StartNotApprovedError, ThreadBinding
from teatree.core.models.deferred_question import DeferredQuestionAudit
from teatree.core.models.question_actions import UNROUTED_AUDIT_ACTION
from teatree.core.owner_dm.dashboard_channel import messaging_for_channel, standing_in
from teatree.core.owner_dm.ticket_dm_delivery import record_ticket_thread_post
from teatree.loop.inbound_reading import InboundIntent, InboundReader, InboundReading, default_reader, memoized_reader
from teatree.loop.owner_identity import OwnerDmOnly, asker_level, owner_is_readable
from teatree.loop.question_binding import (
    AmbiguousCards,
    BoundAnswer,
    CardThreadStop,
    UnmatchedCardThread,
    bind_reply,
    could_be_about_a_card,
    log_coalesced_replies,
)
from teatree.loop.slack_answer.bound_answer import answer_bound_question
from teatree.loop.slack_answer.card_discussion import route_card_result, route_closed_card_reply
from teatree.loop.slack_answer.coalescing import _coalesce, _Unit
from teatree.loop.slack_answer.consumer import Consumer, consumer_of
from teatree.loop.slack_answer.coordinator_conversation import reaches_coordinator
from teatree.loop.slack_answer.coordinator_reaction import retry_coordinator_reactions
from teatree.loop.slack_answer.coordinator_route import replay_lost_turns, route_to_coordinator
from teatree.loop.slack_answer.coordinator_unavailable import announce_unavailable_coordinators
from teatree.loop.slack_answer.delivery import _handle_simple
from teatree.loop.slack_answer.foreign_operator import refuse_unknown_asker
from teatree.loop.slack_answer.orchestration import (
    Coverage,
    WorkOrigin,
    bind_first_contact,
    dispatch_work,
    find_coverage,
    work_fingerprint,
)
from teatree.loop.slack_answer.priority_directive import handle_priority_directive
from teatree.loop.slack_answer.report import SlackAnswerReport
from teatree.loop.slack_answer.session_routing import (
    _acknowledge_dispatch,
    _ambiguous_cards_reply,
    _live_receipt,
    _mark_unit_loop_replied,
    _uncertain_question_reply,
    _unmark_unit_loop_replied,
)
from teatree.loop.slack_answer.simple_answer import is_status_question, status_binding_reader
from teatree.loop.slack_answer.thread_readback import bot_reply_match_in_thread
from teatree.loop.slack_answer.vocabulary import InboundReaction
from teatree.types import AskerLevel

logger = logging.getLogger(__name__)

_BATCH = 10
type MessagingResolver = Callable[[str], MessagingBackend | None]


def _default_resolver(overlay: str) -> MessagingBackend | None:
    from teatree.core.backend_factory import messaging_from_overlay

    return messaging_from_overlay(overlay or None)


def _react_eyes_once(backend: MessagingBackend, unit: _Unit) -> bool:
    """No-LLM receipt reaction on every row of the unit, each at most once.

    Claim -> react -> release-on-failure: each row's CAS
    ``mark_eyes_reacted`` claims the slot BEFORE the reaction so a
    concurrent cycle cannot also react; if ``backend.react`` raises, the
    claim is released so the row is reacted again next cycle instead of
    carrying a receipt for a reaction that never landed. The raise still
    propagates to the per-unit handler in :func:`run_slack_answer_cycle`,
    which logs and moves on — the released row simply retries.
    """
    reacted = False
    for row in unit.rows:
        if row.eyes_reacted_at is not None or not row.mark_eyes_reacted():
            continue
        try:
            backend.react(channel=row.channel, ts=row.slack_ts, emoji=InboundReaction.RECEIVED)
        except Exception:
            row.unmark_eyes_reacted()
            raise
        reacted = True
    return reacted


def _handle_noted(backend: MessagingBackend, unit: _Unit) -> bool:
    """React 🙏 NOTED on the lead, mark the whole unit answered, NO thread reply.

    NOTED, not DONE. A "thanks" closes nothing and an FYI asks for nothing, so
    the honest symbol says "read, nothing to do" — the completion emoji here
    would claim the factory finished something it was never asked to start.

    Claim -> react -> release-on-failure: the unit's loop-reply CAS
    claims the slot BEFORE the reaction (so a concurrent cycle that lost the
    CAS skips), then the reaction lands; if it raises, the whole unit's claim
    is released so the unit re-enters ``loop_unreplied()`` and retries next
    cycle. Mirrors ``react_merge_on_post``'s claim/release pattern.
    """
    if not _mark_unit_loop_replied(unit, PendingChatInjection.AnswerKind.ACK):
        return False
    try:
        backend.react(channel=unit.channel, ts=unit.slack_ts, emoji=InboundReaction.NOTED)
    except Exception:
        _unmark_unit_loop_replied(unit)
        raise
    return True


def _react_done(backend: MessagingBackend, unit: _Unit) -> None:
    """A failed reaction cannot retry an answer that already landed."""
    try:
        backend.react(channel=unit.channel, ts=unit.slack_ts, emoji=InboundReaction.DONE)
    except Exception as exc:  # noqa: BLE001 — the answer landed; a missing emoji never re-posts it
        logger.warning("Completion react failed for %s/%s: %s", unit.channel, unit.slack_ts, exc)


def _orchestrate(backend: MessagingBackend, unit: _Unit, reading: InboundReading, report: SlackAnswerReport) -> None:
    """Dedupe the request, then either dispatch ONE lane or report the covering one.

    The lead's CAS ``mark_loop_replied("delegated")`` is claimed FIRST and stays
    the idempotency boundary, so a concurrent cycle that lost it does nothing at
    all. Inside that claim the coverage question is asked before anything is
    created, so a repeated report of the
    same problem cannot mint a rival lane in a shared checkout.

    EVERY failure path under the claim releases it, because the claim is what
    removes the unit from ``loop_unreplied()``: a coverage lookup that raises, a
    dispatch that dies part-way through its Ticket/Session/Task writes, an
    undeliverable coverage report, or a failed 🔧 reaction would each otherwise
    retire the owner's message with no lane and no reply. Every one is retry-safe —
    the retry finds the lane it just minted
    (:attr:`~teatree.loop.slack_answer.orchestration.CoverageKind.THIS_MESSAGE`),
    so it re-reacts instead of dispatching twice.

    A fresh dispatch posts no prose, bound thread or not: the reactions
    carry it. A COVERED request names its lane.
    """
    if not _mark_unit_loop_replied(unit, PendingChatInjection.AnswerKind.DELEGATED):
        return
    try:
        _dispatch_or_report(backend, unit, reading, report)
    except Exception:
        _unmark_unit_loop_replied(unit)
        raise


def _dispatch_or_report(
    backend: MessagingBackend, unit: _Unit, reading: InboundReading, report: SlackAnswerReport
) -> None:
    """The claimed body of :func:`_orchestrate` — dispatch ONE lane, or name the covering one."""
    origin = WorkOrigin.of_unit(unit, level=AskerLevel.ADMIN)
    coverage = find_coverage(
        fingerprint=work_fingerprint(reading, unit.text),
        slack_ts=origin.slack_ts,
        coalesced_ts=origin.coalesced_ts,
        overlay=origin.overlay,
        text=origin.text,
    )
    if coverage is not None and not coverage.is_this_messages_own_lane:
        if _report_coverage(backend, unit, coverage):
            report.covered += 1
        else:
            _unmark_unit_loop_replied(unit)
        return
    if coverage is None:
        try:
            dispatch_work(reading=reading, fingerprint=work_fingerprint(reading, unit.text), origin=origin)
        except StartNotApprovedError as refused:
            logger.info("Slack message %s starts no work: %s", unit.slack_ts, refused)
            return
    _acknowledge_dispatch(backend, unit, report)


def _report_coverage(backend: MessagingBackend, unit: _Unit, coverage: Coverage) -> bool:
    """Tell the owner which lane already has this; ``True`` once it is delivered.

     Same post/read-back discipline as the answer path, keyed on the thread ROOT,
    so the message is confirmed visible before the claim is kept. The
     unit is then reacted 🔧 IN FLIGHT — the covering lane is running, which is
     not the same as finished.
    """
    thread_root = WorkOrigin.of_unit(unit).answer_root
    floor = unit.rows[-1].slack_ts
    matched_ts = bot_reply_match_in_thread(backend, channel=unit.channel, thread_root=thread_root, after_ts=floor)
    if matched_ts is None:
        post = backend.post_reply(
            channel=unit.channel,
            ts=unit.slack_ts,
            text=f"Already covered by {coverage.describe()} — not dispatching a second lane.",
        )
        posted_ts = post.get("ts")
        matched_ts = (
            bot_reply_match_in_thread(
                backend, channel=unit.channel, thread_root=thread_root, after_ts=floor, expected_ts=posted_ts
            )
            if post.get("ok") is True and isinstance(posted_ts, str)
            else None
        )
        if matched_ts is None:
            return False
    record_ticket_thread_post(unit.channel, thread_root, matched_ts)
    for row in unit.rows:
        row.observe_confirmed_loop_reply()
    backend.react(channel=unit.channel, ts=unit.slack_ts, emoji=InboundReaction.IN_FLIGHT)
    return True


def _answer_or_acknowledge_question(
    backend: MessagingBackend, unit: _Unit, report: SlackAnswerReport, bound: BoundAnswer | None
) -> bool:
    if answer_bound_question(backend, unit, bound, on_done=_react_done):
        report.answered_question += 1
        return True
    if unit.lead.answer_kind == PendingChatInjection.AnswerKind.QUESTION_REPLY:
        return _uncertain_question_reply(backend, unit, report)
    return False


def _handle_priority(
    backend: MessagingBackend,
    unit: _Unit,
    report: SlackAnswerReport,
    binding: ThreadBinding | None,
    *,
    eligible: bool,
) -> bool:
    outcome = handle_priority_directive(backend, unit, report, binding) if eligible else "none"
    if outcome in {"confirmed", "retry"}:
        if outcome == "confirmed":
            _react_done(backend, unit)
        return True
    if outcome in {"mixed_on", "mixed_off"}:
        try:
            backend.react(channel=unit.channel, ts=unit.slack_ts, emoji="zap" if outcome == "mixed_on" else "sleeping")
        except Exception:
            logger.warning(
                "Priority marker failed for %s/%s, routing continues", unit.channel, unit.slack_ts, exc_info=True
            )
    return False


def _answer_status_request(
    backend: MessagingBackend,
    unit: _Unit,
    report: SlackAnswerReport,
    binding: ThreadBinding | None,
    routing_reader: InboundReader,
) -> None:
    outcome = _handle_simple(backend, unit, binding, on_done=_react_done)
    if outcome == "simple":
        report.answered_simple += 1
    elif outcome == "needs_work":
        _orchestrate(backend, unit, routing_reader(unit.text), report)


def _settle_unaddressed(unit: _Unit) -> None:
    """A message nobody consumes is settled without a reaction, a reply or a model turn."""
    _mark_unit_loop_replied(unit, PendingChatInjection.AnswerKind.ACK)


def _process_unit(
    backend: MessagingBackend,
    unit: _Unit,
    report: SlackAnswerReport,
    reader: InboundReader,
) -> None:
    if not OwnerDmOnly(backend).admits_unit(unit.lead.user_id, unit.channel):
        _settle_unaddressed(unit)
        return
    level = standing_in(unit.channel, unit.lead.user_id, lambda: asker_level(unit.lead.user_id, backend))
    binding = (
        ThreadBinding.objects.filter(overlay=unit.overlay, channel=unit.channel, thread_ts=unit.lead.thread_ts).first()
        if unit.lead.thread_ts
        else None
    )
    about_a_card = level is not AskerLevel.UNKNOWN and could_be_about_a_card(unit.lead)
    consumer = consumer_of(unit, level, binding, about_a_card=about_a_card, mentions_bot=unit.lead.bot_mention)
    if consumer is Consumer.REFUSE:
        if owner_is_readable(backend):
            refuse_unknown_asker(backend, unit, report)
        return
    if consumer is Consumer.NOBODY:
        _settle_unaddressed(unit)
        return
    if consumer is Consumer.BRAKE:
        route_to_coordinator(backend, unit, report, binding)
        return
    if _react_eyes_once(backend, unit):
        report.eyes_reacted += 1
    if consumer is Consumer.COORDINATOR:
        _coordinator_turn(backend, unit, report, binding, level)
    elif level is AskerLevel.COLLEAGUE:
        _colleague_turn(backend, unit, report, binding, reader)
    else:
        _admin_turn(backend, unit, report, binding, reader)


def _coordinator_turn(
    backend: MessagingBackend,
    unit: _Unit,
    report: SlackAnswerReport,
    binding: ThreadBinding | None,
    level: AskerLevel,
) -> None:
    """The coordinator's message: an admin's priority marker or open escalation first, else the session; no reader."""
    if level is AskerLevel.ADMIN and (
        _handle_priority(backend, unit, report, binding, eligible=True)
        or route_card_result(backend, unit, None, report)
    ):
        return
    route_to_coordinator(backend, unit, report, binding)


def _colleague_turn(
    backend: MessagingBackend,
    unit: _Unit,
    report: SlackAnswerReport,
    binding: ThreadBinding | None,
    reader: InboundReader,
) -> None:
    """A colleague answers a card addressed to them or asks the coordinator, never a bound task or a control verb."""
    result = bind_reply(unit.lead, reader=memoized_reader(reader), backend=backend, text=unit.text)
    log_coalesced_replies(unit.rows, result)
    bound = result if isinstance(result, BoundAnswer) else None
    if not _answer_or_acknowledge_question(backend, unit, report, bound):
        route_to_coordinator(backend, unit, report, binding)


def _admin_turn(
    backend: MessagingBackend,
    unit: _Unit,
    report: SlackAnswerReport,
    binding: ThreadBinding | None,
    reader: InboundReader,
) -> None:
    to_coordinator = reaches_coordinator(binding)
    status_request = not to_coordinator and binding is not None and is_status_question(unit.text)
    read = memoized_reader(reader)
    routing_reader = status_binding_reader(read, status_request=status_request)
    result = bind_reply(unit.lead, reader=routing_reader, backend=backend, text=unit.text)
    log_coalesced_replies(unit.rows, result)
    if to_coordinator and binding is not None and _closed_card_thread(result):
        result = None  # their coordinator conversation continues in a thread whose only card is already answered
    bound = result if isinstance(result, BoundAnswer) else None
    if status_request and bound is None:
        _answer_status_request(backend, unit, report, binding, routing_reader)
        return
    if _handle_priority(
        backend,
        unit,
        report,
        binding,
        eligible=bound is None
        and not isinstance(result, AmbiguousCards)
        and not (
            isinstance(result, UnmatchedCardThread)
            and result.reason is not CardThreadStop.CLOSED
            and result.question_id is not None
        ),
    ):
        return
    if route_card_result(backend, unit, result, report, reader=read) or (
        isinstance(result, AmbiguousCards) and _ambiguous_cards_reply(backend, unit, report, result)
    ):
        return
    if binding is not None and not to_coordinator and _live_receipt(backend, unit, report, binding, (read, bound)):
        return
    if route_closed_card_reply(backend, unit, result, report) or _answer_or_acknowledge_question(
        backend, unit, report, bound
    ):
        return

    if to_coordinator:
        route_to_coordinator(backend, unit, report, binding)
    else:
        _route_unbound(backend, unit, report, read, binding)


def _closed_card_thread(result: object) -> bool:
    return isinstance(result, UnmatchedCardThread) and result.reason is CardThreadStop.CLOSED


def _route_unbound(
    backend: MessagingBackend,
    unit: _Unit,
    report: SlackAnswerReport,
    read: InboundReader,
    binding: ThreadBinding | None,
) -> None:
    reading = read(unit.text)
    if reading.needs_nothing:
        if _handle_noted(backend, unit):
            report.acked += 1
            bind_first_contact(unit, reading, binding)
        return
    if reading.intent is InboundIntent.QUESTION and reading.answerable:
        outcome = _handle_simple(backend, unit, binding, on_done=_react_done)
        if outcome == "simple":
            report.answered_simple += 1
            bind_first_contact(unit, reading, binding)
            return
        if outcome == "retry":
            return  # leave unanswered, retry next cycle
        # else: the cheap answer bailed → the question needs a lane after all
    _orchestrate(backend, unit, reading, report)


def run_slack_answer_cycle(
    *,
    messaging_resolver: MessagingResolver | None = None,
    reader: InboundReader | None = None,
    now: dt.datetime | None = None,
) -> SlackAnswerReport:
    """Run one bounded reactive Slack-answer cycle (DI-able, deterministic).

    *messaging_resolver* maps an overlay name to its
    :class:`MessagingBackend` (defaults to the per-overlay factory);
    tests inject a recording fake. *reader* resolves one message's meaning
    (defaults to :func:`~teatree.loop.inbound_reading.default_reader`, the
    model turn with its keyword fallback); a test injects a fixed reading so
    the routing is exercised without a model. *now* controls when pending
    coordinator reactions are retried.
    """
    resolver = messaging_resolver or _default_resolver
    resolved_reader = reader or default_reader()
    report = SlackAnswerReport()

    unrouted_audit = DeferredQuestionAudit.objects.filter(
        action=UNROUTED_AUDIT_ACTION,
        note=OuterRef("slack_ts"),
        question__slack_channel=OuterRef("channel"),
    )
    queue = (
        PendingChatInjection.loop_unreplied()
        .exclude(user_id="")
        .annotate(
            unrouted_audited=Exists(unrouted_audit),
            unrouted_tried_at=Subquery(unrouted_audit.order_by("-resolved_at").values("resolved_at")[:1]),
        )
    )
    rows = list(queue.filter(unrouted_audited=False)[:_BATCH])
    retries = list(queue.filter(unrouted_audited=True).order_by("unrouted_tried_at", "received_at")[:_BATCH])
    units = [*_coalesce(rows), *_coalesce(retries)]
    for unit in units:
        report.processed += len(unit.rows)
        try:
            backend = messaging_for_channel(unit.channel, unit.overlay, resolver, sender=unit.lead.user_id)
            if backend is None:
                report.skipped_no_backend += 1
                continue
            _process_unit(backend, unit, report, resolved_reader)
        except Exception as exc:  # noqa: BLE001 — one bad unit never blocks the rest
            report.errors += 1
            logger.warning("Slack-answer unit (lead row %s) failed: %s", unit.lead.pk, exc)
    retry_coordinator_reactions(resolver, now=now or timezone.now(), limit=_BATCH)
    announce_unavailable_coordinators(resolver, report)
    report.withheld = open_withheld_answers()
    try:
        replay_lost_turns()
    except Exception:
        logger.warning("Replaying the messages whose turn was lost failed; the next cycle retries.", exc_info=True)
    return report


__all__ = ["SlackAnswerReport", "run_slack_answer_cycle"]

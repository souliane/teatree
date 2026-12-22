"""The chaser: one owner card per row that needs the owner, and the owner's answer applied to its row."""

import datetime as dt
import json
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import TYPE_CHECKING

from django.db.models import Max, Q, QuerySet

from teatree.core.backend_factory import messaging_from_overlay
from teatree.core.backend_protocols import MessagingReadRefusedError
from teatree.core.modelkit.answer_text import option_label
from teatree.core.modelkit.card_subject import CardSubject
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.modelkit.plain_sentence import one_sentence
from teatree.core.modelkit.question_card import CardOption, QuestionCard, safe_card_title
from teatree.core.models import Loop
from teatree.core.models.deferred_question import DeferredQuestion, DeferredQuestionError
from teatree.core.models.loop import OverrideLift
from teatree.core.models.owner_card_subject import ticket_subject
from teatree.core.owner_dm.card_send import tell_after_commit
from teatree.core.owner_dm.card_topics import card_thread, reply_is_for
from teatree.ops.models.operator import Operator
from teatree.ops.models.owner_ask import Evidence, OwnerAsk, OwnerAskError, OwnerAskVersion, headline
from teatree.ops.models.owner_ask_confirmation import (
    CONFIRM_LABEL,
    DROP_LABEL,
    Confirmation,
    accept_version,
    confirmer_of,
    is_restatement,
    reading_of,
    settle,
)
from teatree.ops.models.owner_ask_vocabulary import (
    OPEN_STATES,
    Actor,
    AskState,
    EventKind,
    RefKind,
    order_named,
    ordered_off,
)
from teatree.ops.models.owner_proof import NotOwnerProofError, OwnerProof, ProofKind
from teatree.owner_asks.owner_ask_pointer import reply_note
from teatree.owner_asks.owner_ask_settings import stall_after_minutes, stall_card_after_minutes
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.started_tickets.recovery import operational_cause
from teatree.types import ts_seconds
from teatree.utils.command_redaction import scrub

if TYPE_CHECKING:
    from teatree.owner_asks.stall import Stall

MARKER_PREFIX = "factory-owner-ask:"
RESOLVER = "owner-asks"
YES = {"acknowledged", "accept"}
BLOCKER = "Only you can say a request is done or change what you asked."
WHY = "Nothing closes or changes without your word."
RUN_AGAIN = "run again"


class CardKind(StrEnum):
    DELIVERED = "delivered"
    VERSION = "version"
    INPUT = "input"
    STALLED = "stalled"
    ORDER = "order"


@dataclass(frozen=True, slots=True)
class Chase:
    ask: OwnerAsk
    kind: CardKind
    anchor: int
    question: str
    options: tuple[CardOption, ...]
    quoted: str
    round: int = 0
    checked: str = ""
    blocker: str = BLOCKER
    why: str = WHY

    @property
    def stem(self) -> str:
        return f"{MARKER_PREFIX}{self.ask.pk}:{self.kind}:{self.anchor}"

    @property
    def marker(self) -> str:
        return f"{self.stem}:{self.round}" if self.round else self.stem


def _unquoted_card(chase: Chase) -> QuestionCard:
    return QuestionCard(
        decision=AdminDecision.IRREVERSIBLE,
        checked=(one_sentence(chase.checked or f"Ask {chase.ask.pk} is {chase.ask.state}"),),
        blocker=chase.blocker,
        why=chase.why,
        options=chase.options,
        about=ticket_subject(chase.ask.ticket)
        if chase.ask.ticket is not None
        else CardSubject.factory(safe_card_title(chase.ask.title, "A request you made")),
    )


def _card(chase: Chase) -> QuestionCard:
    return _unquoted_card(chase).with_quote(chase.question, chase.quoted)


def _delivery(ask: OwnerAsk) -> Chase:
    delivered = ask.events.filter(kind=EventKind.TRANSITION, to_state=AskState.DELIVERED).last()
    return Chase(
        ask,
        CardKind.DELIVERED,
        delivered.pk,
        f"Do you acknowledge that ask {ask.pk} is delivered?",
        (
            CardOption("acknowledged", "the ask is closed as done", recommended=True),
            CardOption("not yet", "the ask stays open and your reply is kept with it"),
        ),
        ask.title,
    )


def _proposal(ask: OwnerAsk, number: int, words: str) -> Chase:
    return Chase(
        ask,
        CardKind.VERSION,
        number,
        f"Do you accept the proposed change to ask {ask.pk}?",
        (
            CardOption("accept", "the proposed wording takes effect", recommended=True),
            CardOption("keep mine", "your own wording stays in force"),
        ),
        headline(words),
    )


def _restatement(ask: OwnerAsk, number: int, reading: str) -> Chase:
    return Chase(
        ask,
        CardKind.VERSION,
        number,
        f"Should I build ask {ask.pk} as I read it here?",
        (
            CardOption(CONFIRM_LABEL, "I build exactly this reading and nothing beyond it", recommended=True),
            CardOption(DROP_LABEL, "the ask is closed and nothing is built"),
        ),
        reading,
        blocker="Nothing is built until you confirm how I read your request.",
        why="A wrong reading is caught here, before any work is done on it.",
    )


def restatement_problems(ask: OwnerAsk, reading: str) -> list[str]:
    """What would stop the owner's card from showing *reading* whole: a quote the card cannot carry is never dropped."""
    chase = _restatement(ask, 0, reading)
    return _unquoted_card(chase).quote_problems(chase.question, reading)


def _chase_of(ask: OwnerAsk, version: OwnerAskVersion) -> Chase:
    if is_restatement(version):
        return _restatement(ask, version.number, reading_of(version))
    return _proposal(ask, version.number, version.statement)


def _stalled(stall: "Stall") -> Chase:
    minutes = int(stall.idle.total_seconds() // 60)
    question = f"Nothing has worked on ask {stall.ask.pk} for {minutes} minutes: what should happen next?"
    return Chase(stall.ask, CardKind.STALLED, stall.anchor, question, (), stall.ask.title)


def wanted(ask: OwnerAsk, stall: "Stall | None" = None) -> list[Chase]:
    if not ask.is_owner_ask:
        return []
    chases = [_chase_of(ask, v) for v in ask.versions.all() if Confirmation(ask).needs_proposal_answer(v)]
    stalled = stall is not None and stall.idle >= dt.timedelta(
        minutes=stall_after_minutes() + stall_card_after_minutes()
    )
    return [
        *([_delivery(ask)] if ask.state == AskState.DELIVERED else []),
        *chases,
        *([_stalled(stall)] if stall is not None and stalled else []),
    ]


def record_once(chase: Chase, stalled_anchors: dict[int, int] | None = None) -> DeferredQuestion | None:
    current = {chase.ask.pk: chase.anchor} if stalled_anchors is None else stalled_anchors
    if not _still_needed(OwnerAsk.objects.get(pk=chase.ask.pk), chase.kind, chase.anchor, current):
        return None
    asked = DeferredQuestion.objects.filter(Q(dedupe_marker=chase.stem) | Q(dedupe_marker__startswith=f"{chase.stem}:"))
    pending = Q(dismissed_at__isnull=True, answered_at__isnull=True)
    answered = Q(answered_at__isnull=False)
    if chase.kind is CardKind.VERSION:
        answered &= Q(applied_at__isnull=True)
    owner_settled = answered | Q(dismissed_at__isnull=False) & ~Q(resolved_via=DeferredQuestion.ResolvedVia.STALE)
    if chase.kind is CardKind.DELIVERED and (reflagged := _last_stale_flag(chase.ask)) is not None:
        owner_settled &= Q(answered_at__gte=reflagged) | Q(dismissed_at__gte=reflagged)
    if asked.filter(pending | owner_settled).exists() or _answered_in_thread(chase, asked):
        return None
    return record(replace(chase, round=asked.count()))


@dataclass(frozen=True, slots=True)
class Answered:
    answer: str
    proof: OwnerProof
    confirmer: str


@dataclass(frozen=True, slots=True)
class OwnerReply:
    ref: str
    text: str
    at: dt.datetime
    slack_id: str


class ThreadUnreadableError(Exception):
    pass


def _owner_replies(question: DeferredQuestion) -> list[OwnerReply]:
    messaging = messaging_from_overlay(overlay_name=FACTORY_OVERLAY)
    if messaging is None:
        msg = "no messaging backend resolves for the overlay"
        raise ThreadUnreadableError(msg)
    try:
        thread = messaging.fetch_thread_replies(channel=question.slack_channel, thread_ts=card_thread(question))
    except Exception as exc:
        refused = f" ({exc.error_code})" if isinstance(exc, MessagingReadRefusedError) else ""
        msg = f"{type(exc).__name__}{refused}"
        raise ThreadUnreadableError(msg) from exc
    admins = Operator.objects.admin_slack_ids()
    return [
        OwnerReply(
            ref=f"{question.slack_channel}:{message['ts']}",
            text=str(message.get("text", "")),
            at=dt.datetime.fromtimestamp(seconds, tz=dt.UTC),
            slack_id=str(message["user"]),
        )
        for message in thread
        if message.get("user") in admins
        and (seconds := ts_seconds(message["ts"], strict=True)) > ts_seconds(question.slack_ts, strict=True)
        and reply_is_for(question, thread_ts=card_thread(question), reply_ts=str(message["ts"]))
    ]


def _answered_in_thread(chase: Chase, asked: "QuerySet[DeferredQuestion]") -> bool:
    """An owner reply typed in an earlier card's own thread settles the chase; a thread that cannot be read holds it."""
    reflagged = _last_stale_flag(chase.ask) if chase.kind is CardKind.DELIVERED else None
    for question in asked.exclude(slack_ts="").exclude(slack_channel=""):
        try:
            replies = [r for r in _owner_replies(question) if reflagged is None or r.at >= reflagged]
        except ThreadUnreadableError as exc:
            if not chase.ask.events.filter(kind=EventKind.THREAD_UNREADABLE, ref=str(question.pk)).exists():
                chase.ask.log(
                    EventKind.THREAD_UNREADABLE, Actor.LOOP, Evidence(RefKind.CARD, str(question.pk), str(exc))
                )
            return True
        if replies:
            _apply_reply(chase, replies[-1])
            return True
    return False


def _apply_reply(chase: Chase, reply: OwnerReply) -> None:
    if chase.ask.events.filter(ref_kind=ProofKind.OWNER_MESSAGE, ref=reply.ref).exists():
        return
    proof = OwnerProof(kind=ProofKind.OWNER_MESSAGE, ref=reply.ref, slack_id=reply.slack_id, at=reply.at)
    try:
        _settle(chase.ask, chase.kind, chase.anchor, Answered(reply.text, proof, f"slack:{reply.slack_id}"))
    except (OwnerAskError, NotOwnerProofError) as exc:
        chase.ask.log(
            EventKind.NOT_APPLIED, Actor.LOOP, Evidence(RefKind.OWNER_MESSAGE, reply.ref, f"not applied: {exc}")
        )


def ask_ids_awaiting_the_owner() -> set[int]:
    markers = DeferredQuestion.objects.filter(
        dedupe_marker__startswith=MARKER_PREFIX, answered_at__isnull=True, dismissed_at__isnull=True
    ).values_list("dedupe_marker", flat=True)
    return {ask_id for ask_id, kind, _anchor in map(_parsed, markers) if kind is not CardKind.STALLED}


def _last_stale_flag(ask: OwnerAsk) -> dt.datetime | None:
    return ask.events.filter(kind=EventKind.STALE).aggregate(last=Max("created_at"))["last"]


def record(chase: Chase) -> DeferredQuestion:
    blob = json.dumps([{"label": o.label, "description": o.description} for o in chase.options], sort_keys=True)
    row = DeferredQuestion.record(chase.question, options_json=blob, dedupe_marker=chase.marker, card=_card(chase))
    chase.ask.log(EventKind.CHASED, Actor.LOOP, Evidence(RefKind.CARD, str(row.pk), chase.question))
    return row


def ask_for_input(ask: OwnerAsk, raw_question: str) -> DeferredQuestion:
    ask.require_open()
    question = scrub(raw_question)
    if cause := operational_cause(question):
        msg = (
            f"ask:{ask.pk}: that is an operational problem ({cause}); the factory recovers it, "
            "so ask the owner only a design or product question; what they already ordered on Slack is a "
            "recorded owner grant and needs no question"
        )
        raise OwnerAskError(msg)
    asked = DeferredQuestion.objects.filter(dedupe_marker__startswith=f"{MARKER_PREFIX}{ask.pk}:{CardKind.INPUT}:")
    if asked.filter(answered_at__isnull=True, dismissed_at__isnull=True).exists():
        msg = f"ask:{ask.pk} already waits on a question: the owner answers it before a second one is asked"
        raise OwnerAskError(msg)
    try:
        return record(Chase(ask, CardKind.INPUT, asked.count() + 1, question, (), ""))
    except DeferredQuestionError as exc:
        msg = f"the owner's card was refused: {exc}"
        raise OwnerAskError(msg) from exc


def ask_whether_order_stands(
    ask: OwnerAsk, *, loop: str, set_at: dt.datetime | None, reason: str
) -> DeferredQuestion | None:
    """The one card that puts an order holding *loop* off to the owner; none once it was asked, so it is asked once."""
    plain = loop.replace("_", " ")
    chase = Chase(
        ask,
        CardKind.ORDER,
        0 if set_at is None else int(f"{set_at:%Y%m%d}"),
        f"Does your {order_named(set_at)} still hold the {plain} off?",
        (
            CardOption(RUN_AGAIN, "the loop is switched on again", recommended=True),
            CardOption("keep it off", "your order stays until you say otherwise"),
        ),
        scrub(reason),
        checked=f"The {plain} is past its due time",
        blocker="Only you can lift an order you gave.",
        why="The loop stays off until you say so.",
    )
    asked = DeferredQuestion.objects.filter(Q(dedupe_marker=chase.stem) | Q(dedupe_marker__startswith=f"{chase.stem}:"))
    return None if asked.exists() else record(chase)


def _parsed(marker: str) -> tuple[int, CardKind, int]:
    ask_id, kind, anchor, *_round = marker.removeprefix(MARKER_PREFIX).split(":")
    return int(ask_id), CardKind(kind), int(anchor)


def ask_card_ticket_pk(row: DeferredQuestion) -> int | None:
    if not row.dedupe_marker.startswith(MARKER_PREFIX):
        return None
    try:
        ask_id, _kind, _anchor = _parsed(row.dedupe_marker)
    except ValueError:
        return None
    ask = OwnerAsk.objects.filter(pk=ask_id).values_list("ticket_id", "task__ticket_id").first()
    return (ask[0] or ask[1]) if ask is not None else None


def _settle_order(ask: OwnerAsk, row: DeferredQuestion, proof: OwnerProof) -> str:
    if (order := ordered_off(ask.origin_key)) is None:
        msg = f"ask:{ask.pk} names no loop order"
        raise OwnerAskError(msg)
    ask.withdraw(proof)
    ask.record_evidence(Evidence(proof.kind, proof.ref, reply_note(row.answer_text)), actor=Actor.OWNER)
    loop, set_at = order
    plain = loop.replace("_", " ")
    if option_label(row.answer_text).casefold() != RUN_AGAIN:
        return f"The {plain} stays off, as you ordered."
    lifted = Loop.objects.lift_override(loop, set_at=set_at, answer=row)
    if lifted is OverrideLift.LIFTED:
        return f"The {plain} runs again."
    kept = {
        OverrideLift.ANOTHER_STANDS: f"A newer order on the {plain} still stands, so nothing was changed.",
        OverrideLift.NONE_STANDS: f"Your {order_named(set_at)} no longer holds the {plain} off: nothing was changed.",
        OverrideLift.NOT_AN_ADMIN: "Nothing was done: this answer is not an admin's own.",
    }[lifted]
    ask.log(EventKind.NOT_APPLIED, Actor.LOOP, Evidence(proof.kind, proof.ref, kept))
    return kept


def _settle(ask: OwnerAsk, kind: CardKind, anchor: int, given: Answered) -> None:
    yes = option_label(given.answer).casefold() in YES
    if kind is CardKind.DELIVERED and yes:
        ask.acknowledge(given.proof)
    elif kind is CardKind.VERSION:
        _settle_version(ask.versions.get(number=anchor), given, yes=yes)
    else:
        ask.record_evidence(Evidence(given.proof.kind, given.proof.ref, reply_note(given.answer)), actor=Actor.OWNER)


def _settle_version(version: OwnerAskVersion, given: Answered, *, yes: bool) -> None:
    if is_restatement(version):
        settle(version, given.answer, given.proof, confirmer=given.confirmer)
    elif yes:
        accept_version(version, given.proof, confirmer=given.confirmer)
    else:
        version.decline(given.proof)


def _admins_proof(row: DeferredQuestion) -> OwnerProof:
    if not row.answered_by_an_admin:
        msg = f"question {row.pk} was not answered by an admin"
        raise NotOwnerProofError(msg)
    return OwnerProof.from_answered_card(row)


def apply_answer(row: DeferredQuestion) -> bool:
    """The registered applier of every ledger card; the card's thread is told what came of the answer."""
    ask_id, kind, anchor = _parsed(row.dedupe_marker)
    ask = OwnerAsk.objects.get(pk=ask_id)
    said = ""
    try:
        proof = _admins_proof(row)
        if kind is CardKind.ORDER:
            said = _settle_order(ask, row, proof)
        else:
            _settle(ask, kind, anchor, Answered(row.answer_text, proof, confirmer_of(row, proof)))
    except (OwnerAskError, NotOwnerProofError) as exc:
        ask.log(EventKind.NOT_APPLIED, Actor.LOOP, Evidence(RefKind.CARD, str(row.pk), f"not applied: {exc}"))
        said = f"Nothing was done with this answer; the reason is recorded on ask {ask.pk}."
    tell_after_commit(row, said, key=f"owner-ask-applied:{row.pk}")
    return True


def _still_needed(ask: OwnerAsk, kind: CardKind, anchor: int, stalled_anchors: dict[int, int]) -> bool:
    if ask.state not in OPEN_STATES:
        return False
    if kind is CardKind.DELIVERED:
        return ask.state == AskState.DELIVERED
    if kind is CardKind.VERSION:
        version = ask.versions.filter(number=anchor).first()
        return version is not None and Confirmation(ask).needs_proposal_answer(version)
    if kind is CardKind.STALLED:
        return stalled_anchors.get(ask.pk) == anchor
    return True


def retire_obsolete(stalled_anchors: dict[int, int]) -> list[int]:
    pending = DeferredQuestion.objects.filter(
        dedupe_marker__startswith=MARKER_PREFIX, answered_at__isnull=True, dismissed_at__isnull=True
    )
    retired = []
    for row in pending:
        ask_id, kind, anchor = _parsed(row.dedupe_marker)
        if not _still_needed(OwnerAsk.objects.get(pk=ask_id), kind, anchor, stalled_anchors):
            row.mark_stale("the ask no longer needs the owner's word", resolver_id=RESOLVER)
            retired.append(row.pk)
    return retired

"""Word an owner card from its structured facts through the cheap model tier, or decide the owner is not needed.

A card that code builds from a fixed template is held back: the poster only takes rows this module has
composed. For each held row one clean-room model turn (:func:`~teatree.agents.one_shot.run_one_shot_strict`)
reads the card's own facts and answers one of three things:

* **ask** — the owner really must decide: the model writes the question and the one-sentence why,
    both checked by :meth:`QuestionCard.problems` exactly like any owner question. The options, the
    checked facts and the blocker stay the situation's own.
* **drop** — nothing needs deciding (information only, already resolved): the row is dismissed with the
    model's reason on the audit trail. Never for the four owner limits.
* **act** — the recommended option follows from the factory's or the owner's recorded rules: it is applied once
    as a delegated answer and one line with the card's subject says so. Never for the four owner limits.

A card whose facts leave unchecked something a tool could read, or whose option hands the owner a manual step,
is not composed: the factory investigates and acts before it asks. That reply is a verdict, not a failure: it is
stored as the row's ``composition_error`` and never counted, and the row is held, neither worded again nor sent in
its recorded wording (:func:`~teatree.core.modelkit.card_composition.investigation_hold`);
:mod:`teatree.loop.owner_card_hold` routes it from there.

Every failure (no model, a refused credential, any error the model lane raises, a reply that is not JSON, text
the card checks or the send reject) leaves the row unposted and counts against it; the next turn is told what was
wrong. After ``MAX_COMPOSE_FAILURES`` failures the card goes out in its recorded wording instead (the question, the
card's own why and its options, marked ``composition_fallback``), whatever wording rule it breaks, so neither a model
lane that is down nor an ordinary word keeps the owner from a decision; a card with no structured card, or one that
offers what a card may not, has nothing to post and stays held. The why is never cut: the word limit leaves it out.
When the model's question puts the card over the limit, the recorded question, already checked, stands in. Cards
already posted before this gate existed are worded the same way, so the re-ask and resurface paths, which only touch
composed rows, reach them again.
"""

import importlib
import json
import logging
import re
import time
from collections.abc import Callable, Collection, Mapping
from copy import copy
from dataclasses import dataclass, replace
from functools import partial

from django.db import transaction
from django.utils import timezone

from teatree.core.answering.appliers import waits_for_an_admin
from teatree.core.modelkit.card_composition import (
    ERROR_KEY,
    FAILED_AT_KEY,
    FAILURES_KEY,
    FALLBACK_KEY,
    MANUAL_STEP,
    MAX_COMPOSE_FAILURES,
    RELEASED_KEY,
    UNCHECKED,
    WORDED_KEY,
    investigation_hold,
    wording_failures,
)
from teatree.core.modelkit.card_option import CardOption
from teatree.core.modelkit.owner_decision import ADMIN_KEPT_DECISIONS, DIFFERS_PREFIX, SPEND_PREFIX
from teatree.core.modelkit.question_card import ACTED_NOTICE_KEY, JARGON_RULE, URL, QuestionCard
from teatree.core.models.deferred_question import DeferredQuestion, DeferredQuestionError
from teatree.llm.credentials import CredentialError

logger = logging.getLogger(__name__)

RESOLVER_ID = "card-composer"
COMPOSE_PER_PASS = 2
_TURN_TIMEOUT_SECONDS = 45.0
_MIN_TURN_SECONDS = 10.0
_RESERVE_SECONDS = 15.0
NO_CARD_REASON = "the row carries no structured card to word"
#: What every failure of the model lane itself opens with, beside a wording the checks refused.
_NO_WORDING = "the model "
UNPOSTABLE_REASON = "the recorded card is not postable: "
MAX_REASON_CHARS = 300
_LINK_URL = re.compile(r"<(https?://[^|>\s]+)(?:\|[^>]*)?>")

_SYSTEM_PROMPT = (
    "You write the one Slack message a solo operator reads when the software factory could not settle "
    "something alone, or you decide the operator need not be asked. The user message is JSON facts. Reply with ONLY "
    'a JSON object: {"decide": "ask" | "drop" | "act", "reason": "<one short sentence>", "question": "<text>", '
    '"why": "<text>", "unchecked": "<text or empty>", "manual_step": "<text or empty>"}.\n'
    "Choose ask when the operator really must decide. Choose drop only when the facts show nothing needs "
    "deciding (information only, already resolved). Choose act when the recommended option follows from the "
    "factory's own rules or the operator's recorded rules given in the facts: the factory applies it and says so "
    "in one line. Never drop or act when decision_kind is credentials, money_or_plan, public_post or "
    "irreversible.\n"
    "unchecked names, in plain words, anything a checked fact or the blocker says was not checked although the "
    "code, the database, the forge or a tool could read it; manual_step names any option that asks the operator to "
    "find a value, run a command or open a file themselves. Leave both empty when there is none.\n"
    "When asking: question is ONE sentence ending in a question mark, at most 160 characters, naming the "
    "choice in the operator's own terms; why is ONE sentence of at most 200 characters saying why a person is asked "
    "and why the factory cannot decide. The options are fixed: do not restate or change them. Plain English only: "
    "no ticket, pull-request or question numbers, branch names, snake_case words, file paths, commands or "
    "hashes. Keep every link of the draft question in your question as <url|words>, the words saying in plain "
    f"English what it points to. {JARGON_RULE} Use only the facts given; never invent one. "
    "last_refusal, when the facts give one, says why your previous wording was not sent: word it without that. "
    "A refused e2e login may mean a changed password: when the facts say a test site refused an e2e login, the "
    "question names the tenant and the stage and asks about a changed password, and never asks where the login "
    "should come from."
)

_ALERT_PROMPT = (
    "You write ONE short Slack alert for a solo operator. The user message is JSON facts about something that needs "
    "the operator's attention. Reply with ONLY the alert text: plain English, at most 40 words, no heading and no "
    "markup other than the links, saying what happened and what they can do about it. Include every url from the "
    "facts exactly as "
    "given, as a link <url|words> whose words are its title or say what it is; name a ticket or merge request that "
    "way, never by its number alone. Use only the facts given; never invent one."
)
_ALERT_MAX_WORDS = 50

type OneShot = Callable[[str], str | None]


@dataclass(frozen=True, slots=True)
class Composed:
    question: str
    why: str
    fallback: bool = False
    released: bool = False

    def breaches_when_sent(self, row: DeferredQuestion) -> list[str]:
        """The wording rules the send would find broken by *row* worded this way."""
        worded = copy(row)
        worded.evidence = {**row.evidence, "why": self.why, WORDED_KEY: self.question}
        # Reached by name: the send sits behind a module boundary this module does not declare.
        return importlib.import_module("teatree.core.notify_question_drains").CardCheck(worded).wording_breaches()


@dataclass(frozen=True, slots=True)
class Dropped:
    reason: str


@dataclass(frozen=True, slots=True)
class Acted:
    reason: str


@dataclass(frozen=True, slots=True)
class Held:
    reason: str


@dataclass(frozen=True, slots=True)
class Failed:
    reason: str


type Outcome = Composed | Dropped | Acted | Held | Failed


class ModelTurnError(Exception):
    """A model turn that ran and failed; the message is its error class and a short redacted reason."""


@dataclass(frozen=True, slots=True)
class Reply:
    """The model's JSON answer: ``decide`` is ``ask``, ``drop`` or ``act``; the rest is the words it chose."""

    decide: str
    reason: str
    question: str
    why: str
    unchecked: str = ""
    manual_step: str = ""


@dataclass(frozen=True, slots=True)
class ComposeReport:
    composed: int = 0
    dropped: int = 0
    acted: int = 0
    held: int = 0
    failed: int = 0


def _facts(row: DeferredQuestion, card: QuestionCard) -> str:
    refused = str(row.evidence.get(ERROR_KEY) or _NO_WORDING)
    return json.dumps(
        {
            "draft_question": row.question,
            "draft_why": card.why,
            "decision_kind": card.decision.value,
            "checked": list(card.checked),
            "blocker": card.blocker,
            "subject": card.subject,
            "quoted": card.quoted,
            "options": [{"label": o.label, "consequence": o.description} for o in card.options],
            **({} if refused.startswith(_NO_WORDING) else {"last_refusal": refused}),
        },
        ensure_ascii=False,
    )


def _model_turn(
    facts: str, system_prompt: str = _SYSTEM_PROMPT, timeout_seconds: float = _TURN_TIMEOUT_SECONDS
) -> str | None:
    one_shot = importlib.import_module("teatree.agents.one_shot")
    spec = one_shot.OneShotSpec(system_prompt=system_prompt, tier="balanced", timeout_seconds=timeout_seconds)
    try:
        return one_shot.run_one_shot_strict(facts, spec)
    except one_shot.OneShotError as exc:
        raise ModelTurnError(str(exc)) from None


def _clean(value: object) -> str:
    return " ".join(value.split()) if isinstance(value, str) else ""


def _reply_object(raw: str) -> Reply | None:
    start, end = raw.find("{"), raw.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        payload = json.loads(raw[start : end + 1])
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    return Reply(
        decide=_clean(payload.get("decide")),
        reason=_clean(payload.get("reason"))[:MAX_REASON_CHARS],
        question=_clean(payload.get("question")),
        why=_clean(payload.get("why")),
        unchecked=_clean(payload.get("unchecked")),
        manual_step=_clean(payload.get("manual_step")),
    )


def _without_asking(card: QuestionCard, reply: Reply, row: DeferredQuestion) -> Outcome:
    if card.decision in ADMIN_KEPT_DECISIONS:
        return Failed(f"the model proposed to {reply.decide} an owner-kept {card.decision} card")
    if reply.decide == "act" and waits_for_an_admin(row):
        return Failed("the model proposed to act on a card only an admin's answer applies")
    if not reply.reason:
        return Failed(f"the model chose {reply.decide} without a reason")
    return Dropped(reply.reason) if reply.decide == "drop" else Acted(reply.reason)


def _not_investigated(reply: Reply) -> str:
    if reply.unchecked:
        return f"{UNCHECKED}{reply.unchecked}"
    return f"{MANUAL_STEP}{reply.manual_step}" if reply.manual_step else ""


def _judge(card: QuestionCard, reply: Reply, row: DeferredQuestion) -> Outcome:
    """The outcome of *reply*; a card that is only too long takes the recorded question, never failed."""
    if reply.decide in {"drop", "act"}:
        return _without_asking(card, reply, row)
    if reason := _not_investigated(reply):
        return Held(reason)
    recorded_question = row.question
    worded = replace(card, why=reply.why)
    question = reply.question
    dropped = [url for url in _LINK_URL.findall(recorded_question) if url not in question]
    if dropped:
        question = recorded_question
    outcome = _fit(worded, question, recorded_question)
    if dropped and isinstance(outcome, Failed):
        return Failed(f"the question dropped {', '.join(dropped)}; {outcome.reason}")
    return outcome


def _fit(worded: QuestionCard, question: str, recorded_question: str) -> Composed | Failed:
    if not (problems := worded.problems(question)):
        return Composed(question, worded.why)
    if worded.only_too_long(question) and not worded.problems(recorded_question):
        return Composed(recorded_question, worded.why)
    return Failed("; ".join(problems))


def compose_row(
    row: DeferredQuestion, *, one_shot: OneShot | None = None, timeout_seconds: float = _TURN_TIMEOUT_SECONDS
) -> Outcome:
    """What the model made of *row*: the words to post, a reason to drop it, or why nothing usable came back."""
    card = QuestionCard.from_row(row.evidence, row.options_json)
    if card is None:
        return Failed(NO_CARD_REASON)
    try:
        raw = (one_shot or partial(_model_turn, timeout_seconds=timeout_seconds))(_facts(row, card))
    except CredentialError as exc:
        return Failed(f"the model turn was refused: {exc}")
    except ModelTurnError as exc:
        return Failed(f"the model turn failed: {exc}")
    except Exception as exc:
        logger.exception("owner card %s: the model lane raised", row.pk)
        return Failed(f"the model lane raised {type(exc).__name__}")
    reply = _reply_object(raw) if raw else None
    outcome = _judge(card, reply, row) if reply is not None else Failed("the model returned no JSON object")
    breaches = outcome.breaches_when_sent(row) if isinstance(outcome, Composed) else []
    return Failed("; ".join(breaches)) if breaches else outcome


def recorded_wording(row: DeferredQuestion) -> Outcome:
    """The card as recorded, for a row the model could not word: its question, its why and its options.

    A breach of the wording rules does not hold it: the send notes it.
    """
    card = QuestionCard.from_row(row.evidence, row.options_json)
    if card is None:
        return Failed(NO_CARD_REASON)
    if problems := card.content_problems(row.question):
        return Failed(UNPOSTABLE_REASON + "; ".join(problems))
    return Composed(row.question, card.why, fallback=True)


def foreign_links(text: str, supplied: Collection[str]) -> list[str]:
    """The web links in *text*, a link's words included, that are not among the *supplied* ones."""
    targets = (_link_target(found) for found in URL.findall(text))
    return [target for target in targets if target not in supplied]


def _link_target(found: str) -> str:
    target = found.strip("<>").split("|", 1)[0]
    # Slack leaves the punctuation after a bare link out of the link, as a reader does.
    return target if found.startswith("<") else target.rstrip(".,;:!?)'\"")


def compose_alert(facts: Mapping[str, str], *, one_shot: OneShot | None = None) -> str | None:
    """The model's alert text for *facts*, or ``None`` when it cannot be worded.

    The text must be short and carry every ``*_url`` fact verbatim and no other link, so the owner opens only what the
    alert is about.
    """
    try:
        raw = (one_shot or partial(_model_turn, system_prompt=_ALERT_PROMPT))(
            json.dumps(dict(facts), ensure_ascii=False)
        )
    except CredentialError:
        return None
    except ModelTurnError as exc:
        logger.warning("alert wording: the model turn failed: %s", exc)
        return None
    except Exception:
        logger.exception("alert wording: the model lane raised")
        return None
    text = " ".join((raw or "").split())
    links = [value for key, value in facts.items() if key.endswith("_url")]
    if not text or len(text.split()) > _ALERT_MAX_WORDS or any(link not in text for link in links):
        return None
    return None if foreign_links(text, links) else text


def stored_evidence(row: DeferredQuestion) -> Mapping[str, object]:
    stored = DeferredQuestion.objects.filter(pk=row.pk).values_list("evidence", flat=True).first()
    return dict(stored) if isinstance(stored, dict) else {}


def _no_wording_possible(row: DeferredQuestion) -> bool:
    """Whether the recorded wording was already tried and cannot be posted, so no later pass can change that."""
    error = str(row.evidence.get(ERROR_KEY, ""))
    return error == NO_CARD_REASON or error.startswith(UNPOSTABLE_REASON)


def _record_error(row: DeferredQuestion, reason: str, *, counts: bool = True) -> None:
    stored = stored_evidence(row)
    evidence = {
        **stored,
        **({FAILURES_KEY: wording_failures(stored) + 1} if counts else {}),
        ERROR_KEY: reason[:MAX_REASON_CHARS],
        FAILED_AT_KEY: timezone.now().isoformat(),
    }
    changed = DeferredQuestion.objects.filter(pk=row.pk, evidence=row.evidence, composed_at__isnull=True).update(
        evidence=evidence
    )
    if changed:
        row.evidence = evidence
    logger.warning("owner card %s was not composed: %s", row.pk, reason)


def _act(row: DeferredQuestion, reason: str) -> str:
    """Apply the card's recommended option once, as the composer, and leave the one line that says so."""
    card = QuestionCard.from_row(row.evidence, row.options_json)
    recommended = CardOption.recommendation(card.options).choice if card else None
    if card is None or recommended is None:
        _record_error(row, "the model chose act on a card with no recommended option")
        return "failed"
    try:
        applied = row.apply_delegated(
            recommended.label, actor=RESOLVER_ID, rule=reason, evidence={"recommended": recommended.label}
        )
    except DeferredQuestionError as exc:
        _record_error(row, str(exc))
        return "failed"
    if applied is None:
        return "failed"
    subject = card.about.link() if card.about is not None else "a card"
    notice = f"Decided without asking, because {reason.rstrip('.')}: {subject}, {recommended.label}."
    evidence = {**stored_evidence(row), ACTED_NOTICE_KEY: f"{notice} {recommended.description}".strip()}
    DeferredQuestion.objects.filter(pk=row.pk).update(evidence=evidence)
    return "acted"


@transaction.atomic
def settle(row: DeferredQuestion, outcome: Outcome) -> str:
    """Apply *outcome* to *row*; the one writer of ``composed_at``. Returns what happened, or ``failed``."""
    if (
        not DeferredQuestion.objects.select_for_update()
        .filter(pk=row.pk, evidence=row.evidence, answered_at__isnull=True, dismissed_at__isnull=True)
        .exists()
    ):
        return "failed"
    match outcome:
        case Composed(question, why, fallback, released):
            # A card quoting the owner's earlier answer keeps that why: it is what tells them why they are asked again.
            kept = str(row.evidence.get("why", ""))
            evidence = {
                **row.evidence,
                "why": kept if kept.startswith((DIFFERS_PREFIX, SPEND_PREFIX)) else why,
                WORDED_KEY: question,
                **({FALLBACK_KEY: True} if fallback else {}),
                **({RELEASED_KEY: True} if released else {}),
            }
            stamped = DeferredQuestion.objects.filter(
                pk=row.pk,
                evidence=row.evidence,
                composed_at__isnull=True,
                answered_at__isnull=True,
                dismissed_at__isnull=True,
            ).update(evidence=evidence, composed_at=timezone.now())
            return "composed" if stamped else "failed"
        case Dropped(reason):
            row.mark_stale(f"the card composer decided no owner answer is needed: {reason}", resolver_id=RESOLVER_ID)
            return "dropped"
        case Acted(reason):
            return _act(row, reason)
        case Held(reason) | Failed(reason):
            held = isinstance(outcome, Held)
            _record_error(row, reason, counts=not held)
            return "held" if held else "failed"
    return "failed"


def held_cards() -> list[DeferredQuestion]:
    """Owner cards waiting for a model's wording, oldest first, never-posted before already-posted.

    An already-posted card (it went out before the composing gate existed) is worded too: the re-ask and
    resurface paths only reach composed rows. A card held for the factory to investigate waits for no wording.
    """
    pending = DeferredQuestion.owner_pending().uncomposed().order_by("pk")
    waiting = [row for row in pending if not investigation_hold(row.evidence)]
    return [*(row for row in waiting if not row.slack_ts), *(row for row in waiting if row.slack_ts)]


def compose_pending(
    *, limit: int = COMPOSE_PER_PASS, deadline: float | None = None, one_shot: OneShot | None = None
) -> ComposeReport:
    """Compose up to *limit* held owner cards, leaving *_RESERVE_SECONDS* of the pass for posting.

    A row that used up its attempts goes out in its recorded wording, at most *limit* of them per pass so a backlog
    reaches the owner a few cards at a time; it takes no model turn, so it never holds a fresh row back. One with no
    structured card stays held and is named by the doctor.
    Each model turn is clamped to the time the pass has left, so a turn started late cannot outlive it.
    """
    counts = {"composed": 0, "dropped": 0, "acted": 0, "held": 0, "failed": 0}
    rows = held_cards()
    fallbacks = 0
    for row in rows:
        if fallbacks >= limit:
            break
        if wording_failures(row.evidence) >= MAX_COMPOSE_FAILURES and not _no_wording_possible(row):
            fallbacks += 1
            counts[settle(row, recorded_wording(row))] += 1
    turns = 0
    for row in rows:
        if wording_failures(row.evidence) >= MAX_COMPOSE_FAILURES:
            continue
        if turns >= limit:
            break
        timeout = _TURN_TIMEOUT_SECONDS
        if deadline is not None:
            timeout = min(timeout, deadline - time.monotonic() - _RESERVE_SECONDS)
            if timeout < _MIN_TURN_SECONDS:
                break
        turns += 1
        counts[settle(row, compose_row(row, one_shot=one_shot, timeout_seconds=timeout))] += 1
    return ComposeReport(**counts)


def uncomposable_pending() -> list[DeferredQuestion]:
    """The held owner cards the composer gave up on: what the doctor names, since the owner will never see them."""
    return [row for row in held_cards() if wording_failures(row.evidence) >= MAX_COMPOSE_FAILURES]


__all__ = [
    "COMPOSE_PER_PASS",
    "MAX_COMPOSE_FAILURES",
    "MAX_REASON_CHARS",
    "NO_CARD_REASON",
    "RESOLVER_ID",
    "UNPOSTABLE_REASON",
    "Acted",
    "ComposeReport",
    "Composed",
    "Dropped",
    "Failed",
    "Held",
    "ModelTurnError",
    "compose_alert",
    "compose_pending",
    "compose_row",
    "foreign_links",
    "held_cards",
    "recorded_wording",
    "settle",
    "stored_evidence",
    "uncomposable_pending",
]

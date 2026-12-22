"""The owner questions the sweep asks — with safe defaults — and core's halt questions it owns."""

import datetime as dt
import hashlib
import json
import re
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

from django.utils import timezone

from teatree.core.intake.ticket_assessment import Recommendation
from teatree.core.modelkit.owner_decision import SPEND_PREFIX, AdminDecision
from teatree.core.modelkit.plain_sentence import one_sentence
from teatree.core.modelkit.question_card import CardOption, QuestionCard
from teatree.core.models import Ticket
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.newest_task import newest_of
from teatree.core.models.owner_card_subject import ticket_subject
from teatree.core.models.question_text import label_leads
from teatree.types import AdminCardKind

if TYPE_CHECKING:
    from teatree.core.intake.ticket_assessment import Assessment
    from teatree.started_tickets.delivery import Evidence

#: How far back an owner's answer to a ticket's earlier card of the same kind still reads a free-text reply.
EARLIER_ANSWER_WINDOW = dt.timedelta(days=14)
ASK_PREFIX = AdminCardKind.STOPPED_TICKET.value
RECOMMENDED_KEY = "recommended"
DIAGNOSTICS_KEY = "recovery_diagnostics"
EVIDENCE_KEY = "started_ticket_evidence"
SUPERSEDED_BY = "factory started-ticket ladder"
_MARKER_FIELDS = 3
_FAILURE_LINE = re.compile(r"Failure fingerprint: ([0-9a-f]+) \(([^)]*)\)")

#: Core's repair-budget escalations: INTERNAL, so never DM'd, and with no default nothing ever answers them.
CORE_HALT_PREFIXES = ("repair-stall:", "repair-cap:", "repair-halt:", "stuck-redispatch-halt:")


class AskKind(StrEnum):
    HALT = "halt"
    CANCEL = "cancel"


class Answer(StrEnum):
    REWORK = "rework"
    INVESTIGATE = "investigate"
    IGNORE = "ignore"
    RESUME = "resume"
    LIFT = "lift"

    @property
    def shown_label(self) -> str:
        """The words the admin reads and taps for this answer."""
        return _SHOWN[self][0]


#: What the admin reads for each answer, its label then what picking it does; the stored decision stays the key.
_SHOWN: dict[Answer, tuple[str, str]] = {
    Answer.REWORK: ("try again, building on what exists", "keeps the work done"),
    Answer.INVESTIGATE: ("investigate", "find what went wrong first"),
    Answer.IGNORE: ("ignore", "retire the ticket once its work is saved on the forge"),
    Answer.RESUME: ("resume", "start the cancelled step again"),
    Answer.LIFT: ("lift the cap", "one more round, this step only"),
}
_OFFERED: dict[AskKind, tuple[Answer, ...]] = {
    AskKind.HALT: (Answer.REWORK, Answer.INVESTIGATE, Answer.IGNORE, Answer.LIFT),
    AskKind.CANCEL: (Answer.RESUME, Answer.IGNORE),
}
_HALT_QUESTION = "Try again, investigate first, or drop it?"
_STOPPED_FACT = "It stopped for the reason quoted above."
_UNANSWERED = "I bump this card until you answer, and the ticket's work is asked to be saved on the forge meanwhile."
_BLOCKER = {
    AskKind.HALT: "The factory kept trying and could not settle this from what it found.",
    AskKind.CANCEL: "Nothing is running for this ticket, and the factory cannot tell whether its work is still wanted.",
}
#: What a card recommends when its evidence names nothing, and what the factory itself does when no choice is owed:
#: a resume or a lift is never picked for an admin who owes a choice, only by their tap.
DEFAULT_ANSWER = {AskKind.HALT: Answer.INVESTIGATE, AskKind.CANCEL: Answer.RESUME}


@dataclass(frozen=True, slots=True)
class Ask:
    question: DeferredQuestion
    ticket_pk: int
    kind: AskKind

    @property
    def anchor_pk(self) -> int:
        anchor = self.question.dedupe_marker.rsplit(":", 1)[-1]
        return int(anchor) if anchor.isdigit() else 0

    @property
    def names_an_attempt(self) -> bool:
        """A card anchored on an attempt records its failure fingerprint; one anchored on a task records none."""
        return _FAILURE_LINE.search(str(self.question.evidence.get("failure", ""))) is not None


def default_answer(kind: AskKind, *, recommended: str = "") -> Answer:
    """The card's recommendation, or the kind's own action; a lift is never one, a resume only the cancel card's."""
    return Answer(recommended) if recommended in set(Answer) - {Answer.LIFT, Answer.RESUME} else DEFAULT_ANSWER[kind]


def ask_marker(ticket: Ticket, kind: AskKind, anchor_pk: int) -> str:
    return f"{ASK_PREFIX}{ticket.pk}:{kind}:{anchor_pk}"


def repeat_key(ticket: Ticket, kind: AskKind) -> str:
    """The decision a card asks, whichever step it anchors on: the owner answers it once per ticket and kind."""
    return f"{ASK_PREFIX}{ticket.pk}:{kind}"


def parse_ask(question: DeferredQuestion) -> Ask | None:
    parts = question.dedupe_marker.removeprefix(ASK_PREFIX).split(":")
    if not question.dedupe_marker.startswith(ASK_PREFIX) or len(parts) != _MARKER_FIELDS or not parts[0].isdigit():
        return None
    try:
        return Ask(question=question, ticket_pk=int(parts[0]), kind=AskKind(parts[1]))
    except ValueError:
        return None


def prior_ask(marker: str) -> DeferredQuestion | None:
    """The newest row for *marker*, answered or dismissed included, so an ask is never asked twice."""
    return DeferredQuestion.objects.filter(dedupe_marker=marker).order_by("-pk").first()


@dataclass(frozen=True, slots=True)
class Asking:
    """What a card is about: the step it anchors on, what stopped, and when it is asked.

    ``material`` names the facts that would make the owner's earlier answer to this ticket's card stale (its state,
    phase and failure signature); with them an unchanged repeat is answered from that answer instead of asked.
    ``recommended`` is what the evidence supports; a card that names none carries the kind's own default.
    """

    anchor_pk: int
    problem: str
    now: dt.datetime
    material: tuple[tuple[str, str], ...] = ()
    recommended: Answer | None = None
    spend: str = ""
    assessment: "Assessment | None" = None
    diagnostics: str = ""
    display: str = ""


def record_ask(
    ticket: Ticket, kind: AskKind, *, anchor_pk: int, problem: str, now: dt.datetime | None = None
) -> DeferredQuestion:
    return record_evidenced_ask(ticket, kind, Asking(anchor_pk, problem, now or timezone.now()), evidence=None)


def _advised(kind: AskKind, assessment: "Assessment | None") -> Answer | None:
    """The answer the check's advice marks: done is ignore, start is try again or resume, else none."""
    advice = assessment.recommendation if assessment is not None else None
    if advice is Recommendation.CLOSE_AS_DONE:
        return Answer.IGNORE
    if advice is Recommendation.START:
        return Answer.REWORK if kind is AskKind.HALT else Answer.RESUME
    return Answer.INVESTIGATE if advice is not None and kind is AskKind.HALT else None


def _ordered_options(kind: AskKind, recommended: Answer) -> list[tuple[str, str]]:
    """The label and consequence of each answer *kind* offers, the recommended one first."""
    return [_SHOWN[answer] for answer in sorted(_OFFERED[kind], key=lambda answer: answer is not recommended)]


def record_evidenced_ask(
    ticket: Ticket, kind: AskKind, asking: Asking, *, evidence: "Evidence | None"
) -> DeferredQuestion:
    """The card recommends what the *evidence* supports, and with no answer the factory does exactly that."""
    recommended = asking.recommended or _advised(kind, asking.assessment) or DEFAULT_ANSWER[kind]
    ordered = _ordered_options(kind, recommended)
    options = [{"label": label, "description": text} for label, text in ordered]
    blob = json.dumps(options, sort_keys=True, ensure_ascii=False)
    asked = "What should happen next with these findings?" if evidence is not None else "What should happen next?"
    question = _HALT_QUESTION if kind is AskKind.HALT else asked
    diagnostics = f" {asking.diagnostics}" if asking.diagnostics else ""
    problem = f"{asking.problem}{diagnostics}"
    card = QuestionCard(
        decision=AdminDecision.ARCHITECTURE,
        checked=asking.assessment.lines()
        if asking.assessment is not None
        else evidence.facts(kind)
        if evidence is not None
        else (one_sentence(f"The ticket is in state {ticket.state}"), _STOPPED_FACT),
        blocker=_BLOCKER[kind],
        why=f"{SPEND_PREFIX}{asking.spend}." if asking.spend else "The ticket stopped.",
        if_unanswered=_UNANSWERED,
        options=tuple(CardOption(label, text, recommended=index == 0) for index, (label, text) in enumerate(ordered)),
        repeat_key=repeat_key(ticket, kind),
        material=asking.material,
        about=ticket_subject(ticket),
    )
    # A halt's own failure is the news, led by the evidence; a cancel says nothing, so its card quotes the evidence.
    shown = f"{asking.display}{diagnostics}" if asking.display else problem
    halted = (*((f"{evidence.head()}. {shown}",) if evidence is not None else ()), shown, asking.display)
    stated = halted if kind is AskKind.HALT else ()
    quotes = (*stated, *(evidence.quotes() if evidence is not None else ()), one_sentence(problem))
    card = card.with_quote(
        question, next((text for text in quotes if text and not card.quote_problems(question, text)), "")
    )
    if asking.material:
        _key_earlier_answers(ticket, kind, dict(asking.material))
    row = DeferredQuestion.record(
        question,
        options_json=blob,
        options_hash=hashlib.sha256(blob.encode("utf-8")).hexdigest(),
        dedupe_marker=ask_marker(ticket, kind, asking.anchor_pk),
        card=card,
    )
    # The card quote is clipped for readability; planning needs the failure in full.
    row.evidence |= {"failure": asking.problem, RECOMMENDED_KEY: recommended.value}
    if asking.diagnostics:
        row.evidence[DIAGNOSTICS_KEY] = asking.diagnostics
    if evidence is not None:
        row.evidence[EVIDENCE_KEY] = evidence.proof()
    row.save(update_fields=["evidence"])
    if (newest := newest_of(ticket.tasks.all())) is not None:
        from teatree.core.models.blocked_work import request_landing

        request_landing(newest)
    return row


def pending_asks() -> dict[int, Ask]:
    """Ticket pk -> its pending ask."""
    rows = DeferredQuestion.pending().filter(dedupe_marker__startswith=ASK_PREFIX)
    return {ask.ticket_pk: ask for row in rows if (ask := parse_ask(row)) is not None}


def unapplied_answers() -> list[Ask]:
    rows = DeferredQuestion.objects.filter(
        dedupe_marker__startswith=ASK_PREFIX, answered_at__isnull=False, applied_at__isnull=True
    ).order_by("answered_at")
    return [ask for row in rows if (ask := parse_ask(row)) is not None]


def read_answer(text: str) -> Answer | None:
    """The answer a reply leads with, by its shown label, the label's first words or its key; else ``None``."""
    said = " ".join(text.casefold().split())
    for answer in Answer:
        for lead in (*label_leads(answer.shown_label), answer.value):
            if said.startswith(lead) and not said[len(lead) :][:1].isalnum():
                return answer
    return None


def _key_earlier_answers(ticket: Ticket, kind: AskKind, material: dict[str, str]) -> None:
    """Give the ticket's answered cards from before repeat keys a key, so a repeat of them is matched too.

    Such a card names its failure only in its failure text; its ticket state and phase were the ones a card
    with the same failure has now, since the same failure only recurs at the same step.
    """
    earlier = DeferredQuestion.objects.filter(
        dedupe_marker__startswith=f"{ASK_PREFIX}{ticket.pk}:{kind}:",
        answered_at__isnull=False,
        resolved_via__in=DeferredQuestion.OWNER_CHANNELS,
        created_at__gte=dt.datetime.now(tz=dt.UTC) - EARLIER_ANSWER_WINDOW,
    ).exclude(evidence__has_key="repeat_key")
    for row in earlier:
        found = _FAILURE_LINE.search(str(row.evidence.get("failure", "")))
        if found is None:
            continue
        signature = f"{found.group(1)[:12]} ({found.group(2)})"
        row.evidence |= {"repeat_key": repeat_key(ticket, kind), "material": {**material, "failure": signature}}
        row.save(update_fields=["evidence"])

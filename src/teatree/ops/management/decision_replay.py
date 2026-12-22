"""The answered cards, owner messages and events the factory recorded, as the closed questions asked about each of them.

A rule's kind is asked about the words the rule read. The kinds that keep no input are scored on the pairs both
models answered live.
"""

import datetime as dt
import json
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field, replace
from pathlib import Path

from django.core.management.base import CommandError

from teatree.agents.decision import UNCLEAR, Kind, ModelView
from teatree.agents.decision_context import owner_answered, owner_messages, owner_reply, tapped, written_by
from teatree.agents.judge import Question
from teatree.agents.rule_questions import MERGE_ORDER, STANDING_OR_ONCE, event_view, merge_order_view, standing_view
from teatree.core.intake.intent_classifier import reads_free_text
from teatree.core.intake.standing_rule_words import asks_for_a_standing_rule
from teatree.core.modelkit.answer_text import option_label
from teatree.core.modelkit.card_option import CardOption
from teatree.core.modelkit.merge_order import merge_order
from teatree.core.models import IntentClassification, PendingChatInjection
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.question_text import OPTION_NUMBER_RE
from teatree.core.telemetry.decision_record import checked_decision_observations
from teatree.core.telemetry.observation_read import RETENTION_DAYS
from teatree.loop.inbound_reading import intent_question
from teatree.owner_asks.option_reading import ReplyOptions, option_question, settles_question

# The probability the replay calls sure when it counts sure answers that disagree with the reference.
_SURE = 0.9
_WRITTEN_BY_OTHERS = "written by someone other than the owner"
_ANSWERED_AS = PendingChatInjection.AnswerKind
# What the answer cycle did with a message, as the readings that lead there.
_READINGS_BEHIND = {
    _ANSWERED_AS.ACK: frozenset({"fyi", "noise"}),
    _ANSWERED_AS.SIMPLE: frozenset({"answerable_question"}),
    _ANSWERED_AS.DELEGATED: frozenset({"question", "instruction", "correction"}),
}


@dataclass(frozen=True, slots=True)
class Case:
    """``recorded`` is what the factory did; ``key`` makes the same question about the same words one case.

    ``question`` is the language model's turn, for a kind it reads; a rule's kind has none.
    """

    kind: Kind
    view: ModelView
    recorded: frozenset[str]
    case_id: int
    key: tuple[str, ...]
    question: Question | None = None

    @classmethod
    def of(cls, question: Question, recorded: frozenset[str], case_id: int, *key: str) -> "Case | str":
        if question.model is None:
            return "no closed question"
        if not question.model.leaves:
            return _WRITTEN_BY_OTHERS
        return cls(question.kind, question.model, recorded, case_id, (question.kind, *key), question)

    @classmethod
    def ruled(cls, kind: Kind, view: ModelView, chosen: str | None, case_id: int, text: str) -> "Case | str":
        if not text.strip():
            return "no words"
        if not view.leaves:
            return _WRITTEN_BY_OTHERS
        return "no reading" if chosen is None else cls(kind, view, frozenset({chosen}), case_id, (kind, text))


@dataclass(frozen=True, slots=True)
class LivePair:
    kind: str
    agreed: bool
    unclear: bool
    confidence: float
    probability: float
    milliseconds: int | None = None
    input_tokens: int | None = None

    def scored(self, *, half: int) -> "Scored":
        return Scored(
            self.confidence,
            self.probability,
            right=self.agreed,
            unclear=self.unclear,
            half=half,
            milliseconds=self.milliseconds,
            input_tokens=self.input_tokens,
        )

    @classmethod
    def recorded(cls) -> list["LivePair"]:
        rows = checked_decision_observations(window=dt.timedelta(days=RETENTION_DAYS)).rows
        return [
            cls(
                row["kind"],
                agreed=row["llm_choice"] == row["model_choice"],
                unclear=row["model_choice"] == 0,
                confidence=confidence,
                probability=row["model_probability"] or 0.0,
                milliseconds=row["model_ms"],
                input_tokens=row["input_tokens"],
            )
            for row in rows
            if row["llm_choice"] is not None
            and row["model_choice"] is not None
            and (confidence := row["model_confidence"]) is not None
        ]


@dataclass(frozen=True, slots=True)
class Scored:
    confidence: float
    probability: float
    right: bool
    unclear: bool
    half: int
    none_expected: bool = False
    label: str = ""
    milliseconds: int | None = None
    input_tokens: int | None = None


@dataclass
class Tally:
    """A measure is safe from the lowest value at which every answer agreed with the reference: a kind's threshold.

    The threshold is chosen on one half of the cases and tried on the other. An answer is sure once its choice's
    probability reaches the sure line.
    """

    errors: int = 0
    scored: list[Scored] = field(default_factory=list)

    def count(self, scored: Scored) -> None:
        self.scored.append(scored)

    def score(self, reference: frozenset[str], scored: Scored | None) -> None:
        if scored is None:
            self.errors += 1
        else:
            self.count(replace(scored, right=scored.label in reference, none_expected=UNCLEAR in reference))

    def error(self) -> None:
        self.errors += 1

    def safe_from(self, measure: Callable[[Scored], float], *, half: int | None = None) -> float | None:
        picked = [one for one in self.scored if not one.unclear and half in {None, one.half}]
        trusted = None
        for one in sorted(picked, key=lambda one: (-measure(one), one.right)):
            if not one.right:
                break
            trusted = measure(one)
        return trusted

    def shown(self) -> str:
        cases = len(self.scored) + self.errors
        confidence, probability = (self.safe_from(lambda one: one.confidence), self.safe_from(_probability))
        sure_and_wrong = sum(not one.right and not one.unclear and one.probability >= _SURE for one in self.scored)
        return (
            f"{cases} cases, agreement {sum(one.right for one in self.scored)}/{len(self.scored)}, "
            f"sure and wrong {sure_and_wrong}, "
            f"unclear {sum(one.unclear for one in self.scored)}, errors {self.errors}, "
            f"safe from confidence {_shown(confidence)}, safe from probability {_shown(probability)}"
        )

    def cost(self) -> str:
        return (
            f"median {_median([one.milliseconds for one in self.scored])} ms, "
            f"input tokens {_total([one.input_tokens for one in self.scored])}"
        )

    def at(self, threshold: float) -> str:
        """The answers sure at *threshold*, as a kind's policy decides with them, and how many of them are right."""
        sure = [one for one in self.scored if not one.unclear and one.probability >= threshold]
        right = sum(one.right for one in sure)
        return f"sure {len(sure)}, right {right}, wrong {len(sure) - right}"

    def held_out(self) -> str:
        threshold = self.safe_from(_probability, half=0)
        tried = [one for one in self.scored if one.half == 1]
        sure = [one for one in tried if not one.unclear and threshold is not None and one.probability >= threshold]
        rightly_none = sum(one.unclear and one.none_expected for one in tried)
        return (
            f"threshold {_shown(threshold)} from the other half, right {sum(one.right for one in sure)}, "
            f"wrong {sum(not one.right for one in sure)}, asked again {len(tried) - len(sure) - rightly_none}, "
            f"rightly none {rightly_none}"
        )


def _probability(scored: Scored) -> float:
    return scored.probability


def _median(values: list[int | None]) -> str:
    known = sorted(value for value in values if value is not None)
    return str(known[len(known) // 2]) if known else "-"


def _total(values: list[int | None]) -> str:
    known = [value for value in values if value is not None]
    return str(sum(known)) if known else "-"


def _shown(value: float | None) -> str:
    return "none" if value is None else f"{value:.2f}"


@dataclass
class ReplayCorpus:
    cases: list[Case] = field(default_factory=list)
    passed_over: Counter[tuple[Kind, str]] = field(default_factory=Counter)

    @classmethod
    def collect(cls) -> "ReplayCorpus":
        corpus = cls()
        seen: set[tuple[str, ...]] = set()
        for kind, found in (*_cards(), *_owner_messages(), *_owner_words(), *_event_intents()):
            if isinstance(found, Case) and found.key in seen:
                corpus.passed_over[kind, "a duplicate"] += 1
            elif isinstance(found, Case):
                seen.add(found.key)
                corpus.cases.append(found)
            else:
                corpus.passed_over[kind, found] += 1
        return corpus


def _cards() -> Iterator[tuple[Kind, Case | str]]:
    answered = DeferredQuestion.objects.filter(
        answered_at__isnull=False, audience=DeferredQuestion.Audience.ADMIN_QUESTION
    ).prefetch_related("audits")
    for card in answered.order_by("pk"):
        options = CardOption.parse_all(card.options_json)
        kind = Kind.OPTION if options else Kind.SETTLES
        if not owner_answered(card):
            yield kind, f"answered via {card.resolved_via or 'nothing recorded'}"
        elif tapped(card):
            yield kind, "a button"
        elif not (reply := owner_reply(card)):
            yield kind, "no owner message before the answer"
        elif options:
            yield kind, _option_case(card, options, reply)
        else:
            yield (
                kind,
                Case.of(
                    settles_question(card, reply, at=card.answered_at),
                    frozenset({"settled"}),
                    card.pk,
                    card.question,
                    reply,
                ),
            )


def _owner_messages() -> Iterator[tuple[Kind, Case | str]]:
    senders = dict(owner_messages().values_list("idempotency_key", "actor"))
    for row in PendingChatInjection.objects.order_by("pk"):
        if (sender := senders.get(f"slack:{row.channel}:{row.slack_ts}")) is None:
            continue
        readings = _READINGS_BEHIND.get(row.answer_kind)
        if readings is None or not row.text.strip():
            yield Kind.INTENT, "routed without a reading"
        else:
            asked = intent_question(row.text.strip(), writer=written_by(sender=sender))
            yield Kind.INTENT, Case.of(asked, readings, row.pk, row.text.strip())


def _owner_words() -> Iterator[tuple[Kind, Case | str]]:
    """Every owner Slack message as the standing rule and the merge order read it, by the rules as they are now."""
    for event in owner_messages().order_by("pk"):
        words = event.body.strip()
        standing = STANDING_OR_ONCE.label(asks_for_a_standing_rule(words))
        yield Kind.STANDING_RULE, Case.ruled(Kind.STANDING_RULE, standing_view(words), standing, event.pk, words)
        orders = MERGE_ORDER.label(merge_order(words) is not None)
        yield Kind.MERGE_ORDER, Case.ruled(Kind.MERGE_ORDER, merge_order_view(words), orders, event.pk, words)


def _event_intents() -> Iterator[tuple[Kind, Case | str]]:
    """Every classified event whose words alone decided it, with the intent stored then."""
    for row in IntentClassification.objects.select_related("event").order_by("pk"):
        if not reads_free_text(row.event):
            yield Kind.EVENT_INTENT, "decided by its source"
        else:
            words = row.event.body.strip()
            yield (
                Kind.EVENT_INTENT,
                Case.ruled(Kind.EVENT_INTENT, event_view(row.event), row.intent, row.event.pk, words),
            )


def _option_case(card: DeferredQuestion, options: tuple[CardOption, ...], reply: str) -> Case | str:
    """A stored answer that is no option means the factory settled on none of them, which reads as unclear."""
    if OPTION_NUMBER_RE.match(reply) or not ReplyOptions.only_a_model_reads(reply, options):
        return "read without a model"
    label = option_label(card.answer_text)
    settled = label if label in {option.label for option in options} else UNCLEAR
    question = option_question(card, options, reply, at=card.answered_at)
    return Case.of(question, frozenset({settled}), card.pk, card.question, card.options_json, reply)


def read_labels(path: Path) -> dict[tuple[str, int], frozenset[str]]:
    """A JSON object of kinds, each an object of labels by case id."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return {
            (str(kind), int(case_id)): frozenset({str(label)})
            for kind, labels in raw.items()
            for case_id, label in labels.items()
        }
    except (OSError, ValueError, AttributeError) as unreadable:
        msg = f"cannot read the labels file {path} as labels by case id within each kind: {unreadable}"
        raise CommandError(msg) from unreadable


__all__ = ["Case", "LivePair", "ReplayCorpus", "Scored", "Tally", "read_labels"]
